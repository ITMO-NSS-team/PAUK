from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict, deque
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from pauk.jobs.locks import Busy, held, this_process
from pauk.models import ClassificationStatus, CodeLink, LinkOccurrence, Publication, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.repository import LINK_REPOSITORY_FIELDS, relevance_title_key
from pauk.sources.llm import (
    BadRequestGuard,
    ChatCompletionsClient,
    CliFailureStreak,
    CliStoppedError,
    CliUnusableError,
    LlmClient,
    LlmConfigurationError,
    SubscriptionLimitError,
    kill_running_clis,
    llm_client,
    parse_provider,
    require_http_credentials,
)
from pauk.storage import LlmLogStore
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import deduplicate_repo_urls

from .base import EnrichmentStage
from .code_links import ARCHIVED_DEPOSIT_REASON, CONTEXT_WINDOW

logger = logging.getLogger(__name__)

# Keep evidence near 12,000 characters while sampling each source type.
MODEL_CONTEXT_LIMIT = 12
CONTEXT_OVERLAP_THRESHOLD = 0.8
AMBIGUOUS_URL_REASON = "ambiguous_url_extraction"

PROMPT_TEMPLATE = """You help analyze scientific publications.

Publication:
  Title: {title}

A link was found in its materials:
  URL: {url}

Contexts of this link selected for analysis:
{contexts}

Question: is this a repository/model/dataset RELEASED BY THE AUTHORS of this
paper as accompanying material, or is it a mention of someone else's tool?

Signs of an authors' artifact: "our code is available at", "we release",
"our code is available"; the username/organization in the URL resembles an
author's name or affiliation.
Signs of an external tool: a link in the reference list; a well-known external
library (PyTorch, BERT, Llama); phrases such as "we use", "based on", "following [N]".

Consider all provided contexts together. If the evidence is insufficient or the
contexts contradict each other, return null in the is_authors_artifact field.

Return STRICTLY valid JSON without markdown:
{{"is_authors_artifact": null, "confidence": 0.0, "reason": "one short sentence"}}
"""


def _is_manual_verdict(link: CodeLink) -> bool:
    """Recognize the evidence-free positive verdict written by the manual-add recipe."""
    return (
        not link.occurrences
        and link.is_relevant is True
        and link.llm_confidence is None
        and link.llm_reason is None
    )


def _source_hint(occurrence: LinkOccurrence) -> str:
    if occurrence.source == "deposit_title":
        return "archived deposit title"
    if occurrence.source == "citation":
        return f"in-text citation [{occurrence.reference_label}], page {occurrence.page_number}"
    if occurrence.source == "reference":
        label = f" [{occurrence.reference_label}]" if occurrence.reference_label else ""
        return f"reference list{label}, page {occurrence.page_number}"
    if occurrence.source == "pdf_annotation":
        return f"PDF clickable region, page {occurrence.page_number}"
    if occurrence.page_number is None:
        return "OpenAlex abstract (limited context)"
    return f"PDF visible text, page {occurrence.page_number}"


def _unique_context_occurrences(occurrences: list[LinkOccurrence]) -> list[LinkOccurrence]:
    unique: list[LinkOccurrence] = []
    seen: set[tuple] = set()
    for occurrence in occurrences:
        context = " ".join((occurrence.context or "").split()) or "(empty context)"
        key = (
            occurrence.pdf_id,
            occurrence.page_number,
            context,
            occurrence.source,
            occurrence.reference_label,
        )
        if key not in seen:
            seen.add(key)
            unique.append(occurrence)
    return unique


def _model_occurrences(
    occurrences: list[LinkOccurrence], limit: int = MODEL_CONTEXT_LIMIT
) -> list[LinkOccurrence]:
    unique: list[LinkOccurrence] = []
    for occurrence in _unique_context_occurrences(occurrences):
        if any(_contexts_overlap(occurrence, kept) for kept in unique):
            continue
        unique.append(occurrence)
    if len(unique) <= limit:
        return unique

    selected: set[int] = set()
    sources: set[str | None] = set()
    for index, occurrence in enumerate(unique):
        if len(selected) >= limit:
            break
        if occurrence.source not in sources:
            sources.add(occurrence.source)
            selected.add(index)
    for index in range(len(unique)):
        if len(selected) >= limit:
            break
        occurrence = unique[index]
        if not any(
            (unique[kept].pdf_id, unique[kept].page_number) == (occurrence.pdf_id, occurrence.page_number)
            for kept in selected
        ):
            selected.add(index)
    for index in range(len(unique)):
        if len(selected) >= limit:
            break
        selected.add(index)
    return [occurrence for index, occurrence in enumerate(unique) if index in selected]


def _contexts_overlap(first: LinkOccurrence, second: LinkOccurrence) -> bool:
    # Split link annotations must not exhaust the budget with nearly identical windows.
    if (first.pdf_id, first.page_number, first.source, first.reference_label) != (
        second.pdf_id, second.page_number, second.source, second.reference_label
    ) or any(value is None for value in (first.text_start, first.text_end, second.text_start, second.text_end)):
        return False
    first_start, second_start = max(0, first.text_start - CONTEXT_WINDOW), max(0, second.text_start - CONTEXT_WINDOW)
    first_end, second_end = first.text_end + CONTEXT_WINDOW, second.text_end + CONTEXT_WINDOW
    overlap = min(first_end, second_end) - max(first_start, second_start)
    return overlap >= CONTEXT_OVERLAP_THRESHOLD * min(first_end - first_start, second_end - second_start)


def _format_contexts(
    occurrences: list[LinkOccurrence], limit: int | None = MODEL_CONTEXT_LIMIT
) -> str:
    if not occurrences:
        return "[1] Unknown source\n\"\"\"\n(empty context)\n\"\"\""

    unique = _unique_context_occurrences(occurrences)
    selected = unique if limit is None else _model_occurrences(unique, limit)
    blocks: list[str] = []
    for occurrence in selected:
        context = " ".join((occurrence.context or "").split()) or "(empty context)"
        source_hint = _source_hint(occurrence)
        if occurrence.pdf_id:
            source_hint += f", PDF {occurrence.pdf_id}"
        blocks.append(
            f"[{len(blocks) + 1}] Source: {source_hint}\n"
            f'\"\"\"\n{context}\n\"\"\"'
        )
    if len(selected) < len(unique):
        blocks.append(
            f"Another {len(unique) - len(selected)} context(s) were saved "
            "but omitted due to the request size limit or overlapping windows."
        )
    return "\n\n".join(blocks)


def _build_prompt(title: str | None, url: str, occurrences: list[LinkOccurrence]) -> str:
    return PROMPT_TEMPLATE.format(
        title=title or "(untitled)",
        url=url,
        contexts=_format_contexts(occurrences),
    )


def _parse_verdict(result: dict) -> tuple[bool | None, float, str | None]:
    if "is_authors_artifact" not in result:
        raise ValueError("model response has no is_authors_artifact field")
    verdict = result["is_authors_artifact"]
    if verdict is not True and verdict is not False and verdict is not None:
        raise ValueError("is_authors_artifact must be true, false, or null")

    confidence = result.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a number between 0 and 1")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be a number between 0 and 1")

    reason = result.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("reason must be a string or null")
    normalized_reason = reason.strip() or None if reason is not None else None
    return verdict, float(confidence), normalized_reason


def _update_publication_code(publication: Publication, links: list[CodeLink]) -> None:
    urls = deduplicate_repo_urls(
        link.url for link in links
        if link.is_relevant is True and not link.url_ambiguous
    )
    publication.has_code = bool(urls)
    if not urls:
        publication.code_url = None
        return
    # The GUI expects the URL list as JSON text.
    publication.code_url = json.dumps(urls, ensure_ascii=False)


def _matching_answers(
    current: RepoLink, before: RepoLink, result: RepoLink,
) -> Iterator[tuple[CodeLink, CodeLink]]:
    """Reuse answers for links with unchanged evidence and prior verdicts."""
    answers: dict[str, deque[CodeLink]] = defaultdict(deque)
    for original, answer in zip(before.links, result.links, strict=True):
        if original != answer:
            answers[original.model_dump_json(exclude=LINK_REPOSITORY_FIELDS)].append(answer)
    for link in current.links:
        matches = answers.get(link.model_dump_json(exclude=LINK_REPOSITORY_FIELDS))
        if matches:
            yield link, matches.popleft()


class _EvidenceChanged(Exception):
    """The publication or its links changed before finalization."""


@dataclass
class _PublicationJob:
    publication: Publication
    before: RepoLink
    result: RepoLink
    provider_error: str | None = None


def _extraction_pending(pub: Publication) -> bool:
    state = pub.processing.get("code_links")
    return state is not None and state.status == ProcessingStatus.NOT_STARTED


class LinkRelevanceStage(EnrichmentStage):
    """Determine which code links point to artifacts released by the authors."""

    name = "link_relevance"
    progress_label = "Code links: assessing whether they are authors' artifacts"

    def run(self) -> dict[str, int]:
        publications = {
            pub.id: pub for pub in self.prepared.read_models("publications", Publication)
            if self.selected("publications", pub.id)
        }
        rows = self.prepared.read_models("repo_links", RepoLink)
        candidates: deque[str] = deque()
        needs_llm = False
        for row in rows:
            pub = publications.get(row.publication_id)
            if pub is None or _extraction_pending(pub) or (not self.force and not self._eligible(pub, row)):
                continue
            candidates.append(row.publication_id)
            if not needs_llm:
                needs_llm = self._needs_llm(row, self._refresh_indices(pub, row))
        if not candidates:
            return {"publications": 0}

        provider = self.config.provider_for(self.name)
        provider_name = parse_provider(provider)[0]
        is_cli = provider_name in {"claude", "codex"}
        if needs_llm:
            self._require_credentials()
        cli_failures = CliFailureStreak() if is_cli else None
        workers = min(self.config.link_relevance_concurrency, len(candidates))
        total, done, changed = len(candidates), 0, 0
        reported = float("-inf")
        stop = threading.Event()
        owner = f"{this_process()}:{uuid4().hex}"
        local = threading.local()
        http_clients: list[ChatCompletionsClient] = []
        bad_requests = BadRequestGuard()
        log = LlmLogStore(self.prepared.db, "llm_logs_link_relevance")
        pending: dict[Future[None], tuple[_PublicationJob, ExitStack]] = {}
        failure: BaseException | None = None
        logger.info("link_relevance: %d publication(s), %d worker(s), provider=%s", total, workers, provider)

        def classify(job: _PublicationJob) -> None:
            try:
                for link in job.result.links:
                    if stop.is_set():
                        break
                    if link.classification_status == ClassificationStatus.CLASSIFIED:
                        continue
                    if link.url_ambiguous:
                        link.set_verdict(ClassificationStatus.CLASSIFIED, reason=AMBIGUOUS_URL_REASON)
                        continue
                    if not hasattr(local, "client"):
                        local.client = llm_client(
                            provider, timeout=self.config.request_timeout,
                            api_key=self.config.openrouter_api_key, openrouter_model=self.config.llm_model,
                            proxy_url=self.config.openrouter_proxy_url, cancel=stop,
                            cli_failures=cli_failures, stop_on_quota=True,
                            **self.config.cloudru_options,
                        )
                        if isinstance(local.client, ChatCompletionsClient):
                            local.client.bad_request_guard = bad_requests
                            require_http_credentials(local.client)
                            http_clients.append(local.client)
                    self._judge(job, link, local.client, log, stop)
            except (CancelledError, CliStoppedError):
                if not stop.is_set():
                    stop.set()
                    raise
            except BaseException:
                stop.set()
                raise

        def finish(future: Future[None]) -> None:
            nonlocal done, changed, failure
            job, lease = pending.pop(future)
            try:
                with lease:
                    if future.cancelled():
                        return
                    try:
                        future.result()
                    except BaseException as error:
                        failure = failure or error
                    if self._save(job):
                        changed += 1
            finally:
                done += 1

        def heartbeat() -> None:
            nonlocal reported
            if self.on_progress is not None and (moment := monotonic()) - reported >= self.REPORT_SECONDS:
                self.on_progress(self.progress_label, done, total)
                reported = moment

        with self.progress_bar(total=total, unit="publication") as bar:
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pauk-link-relevance")
            try:
                while (candidates or pending) and not stop.is_set():
                    heartbeat()
                    for _ in range(len(candidates)):
                        if len(pending) >= workers or stop.is_set():
                            break
                        heartbeat()
                        pub_id = candidates.popleft()
                        with ExitStack() as lease:
                            try:
                                lease.enter_context(held(self.prepared.db, f"link_relevance:{pub_id}", owner))
                            except Busy:
                                candidates.append(pub_id)
                                continue
                            try:
                                job = self._prepare(pub_id)
                            except (_EvidenceChanged, PreparedRowMissing):
                                job = None
                            if job is None:
                                done += 1
                                bar.update()
                                continue
                            future = pool.submit(classify, job)
                            pending[future] = job, lease.pop_all()
                    if pending:
                        ready, _ = wait(pending, timeout=self.REPORT_SECONDS, return_when=FIRST_COMPLETED)
                        for future in ready:
                            finish(future)
                            bar.update()
                    elif candidates:
                        stop.wait(self.REPORT_SECONDS)
                if not stop.is_set():
                    heartbeat()
            except BaseException as error:
                failure = failure or error
                stop.set()
                for client in tuple(http_clients):
                    client.cancel()
            finally:
                stop.set()
                if is_cli and any(not future.done() for future in pending):
                    kill_running_clis(cancel=stop)
                try:
                    for future in pending:
                        future.cancel()
                    while pending:
                        ready = {future for future in pending if future.done()}
                        if not ready:
                            ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                        for future in ready:
                            try:
                                finish(future)
                            except BaseException as error:
                                if failure is None:
                                    failure = error
                                else:
                                    logger.exception("link_relevance: could not checkpoint publication")
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)
                    for client in http_clients:
                        client.close()
        if failure is not None:
            raise failure
        logger.info("link_relevance: done, %d publication(s) processed", changed)
        return {"publications": changed}

    def _eligible(self, pub: Publication, row: RepoLink) -> bool:
        state = pub.processing.get(self.name)
        if state is None or state.status in {ProcessingStatus.NOT_STARTED, ProcessingStatus.FAILED}:
            return True
        if state.status not in {ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED_EMPTY}:
            return False
        title_key = relevance_title_key(pub.title)
        return (
            any(link.classification_status != ClassificationStatus.CLASSIFIED
                or link.llm_title_key not in (None, title_key) for link in row.links)
            or (state.request_key is not None and state.request_key != row.relevance_key(pub.title))
        )

    def _require_credentials(self) -> None:
        provider = parse_provider(self.config.provider_for(self.name))[0]
        if provider in {"cloudru", "openrouter"}:
            key_setting = "CLOUDRU_API_KEY" if provider == "cloudru" else "OPENROUTER_API_KEY"
            if not getattr(self.config, key_setting.lower()).strip():
                raise LlmConfigurationError(f"{key_setting} not set")

    @staticmethod
    def _needs_llm(row: RepoLink, refresh: set[int]) -> bool:
        return any(
            not link.url_ambiguous and (index in refresh or link.classification_status != ClassificationStatus.CLASSIFIED)
            for index, link in enumerate(row.links)
        )

    def _refresh_indices(self, pub: Publication, row: RepoLink) -> set[int]:
        state = pub.processing.get(self.name)
        title_key = relevance_title_key(pub.title)
        previous_title_key = state.request_key.partition(":")[0] if state and state.request_key else None
        return {
            index for index, link in enumerate(row.links)
            if (self.force or (link.llm_title_key or previous_title_key) not in (None, title_key))
            and link.llm_reason != ARCHIVED_DEPOSIT_REASON and not _is_manual_verdict(link)
        }

    def _prepare(self, pub_id: str) -> _PublicationJob | None:
        pub = self._current_publication(pub_id)
        row = self._current_links(pub_id)
        if pub is None or row is None or _extraction_pending(pub):
            return None
        state = pub.processing.get(self.name)
        if not self.force and not self._eligible(pub, row):
            return None
        refresh = self._refresh_indices(pub, row)
        if self._needs_llm(row, refresh):
            self._require_credentials()

        def begin(current: Publication) -> None:
            if (_extraction_pending(current) or current.title != pub.title
                    or current.processing.get(self.name) != state):
                raise _EvidenceChanged
            current.processing[self.name] = ProcessingState(
                request_key=row.relevance_key(pub.title), attempts=state.attempts if state else 0,
            )

        pub = self.prepared.modify_model("publications", pub_id, Publication, begin, in_group=True)
        if refresh:
            reset = row.model_copy(deep=True)
            for index in refresh:
                reset.links[index].set_verdict(ClassificationStatus.PENDING)
            row = self._save_links(row, reset)
        return _PublicationJob(pub, row, row.model_copy(deep=True))

    def _current_publication(self, pub_id: str) -> Publication | None:
        return next(self.prepared.get_models("publications", [pub_id], Publication, in_group=True), None)

    def _current_links(self, pub_id: str) -> RepoLink | None:
        return next(self.prepared.get_models("repo_links", [pub_id], RepoLink, in_group=True), None)

    def _save_links(self, before: RepoLink, result: RepoLink, *, keep_matching: bool = False) -> RepoLink:
        snapshot = before.relevance_snapshot()

        def apply(current: RepoLink) -> None:
            if current.relevance_snapshot() == snapshot:
                answers = zip(current.links, result.links, strict=True)
            elif keep_matching:
                answers = _matching_answers(current, before, result)
            else:
                raise _EvidenceChanged
            for link, answer in answers:
                link.copy_verdict_from(answer)

        return self.prepared.modify_model("repo_links", before.publication_id, RepoLink, apply, in_group=True)

    def _save(self, job: _PublicationJob) -> bool:
        pub = job.publication
        state = pub.processing[self.name]

        def check(current: Publication | None, *, allow_reset: bool = False) -> None:
            if current is None or current.title != pub.title or _extraction_pending(current):
                raise _EvidenceChanged
            current_state = current.processing.get(self.name)
            reset = current_state is None or (
                current_state.status == ProcessingStatus.NOT_STARTED and current_state.request_key is None
            )
            if current_state != state and not (allow_reset and reset):
                raise _EvidenceChanged

        try:
            # Extraction may reopen the assessment while leaving some links intact.
            check(self._current_publication(pub.id), allow_reset=True)
            row = self._save_links(job.before, job.result, keep_matching=True)
            if row.relevance_snapshot() != job.result.relevance_snapshot():
                raise _EvidenceChanged
            resolved = sum(link.classification_status == ClassificationStatus.CLASSIFIED for link in row.links)
            incomplete = resolved != len(row.links)
            failed = any(link.classification_status == ClassificationStatus.FAILED for link in row.links)
            key = row.relevance_key(pub.title)

            def finish(current: Publication) -> None:
                check(current)
                latest = self._current_links(pub.id)
                if latest is None or latest.relevance_key(pub.title) != key:
                    raise _EvidenceChanged
                if not incomplete:
                    _update_publication_code(current, row.links)
                current.processing[self.name] = ProcessingState(
                    status=(ProcessingStatus.FAILED if incomplete else
                            ProcessingStatus.COMPLETED if row.links else ProcessingStatus.COMPLETED_EMPTY),
                    request_key=key,
                    attempts=state.attempts + 1,
                    finished_at=datetime.now(UTC),
                    result_count=resolved,
                    error=job.provider_error or ("llm request failed" if failed else "interrupted" if incomplete else None),
                )

            self.prepared.modify_model("publications", pub.id, Publication, finish, in_group=True)
        except (_EvidenceChanged, PreparedRowMissing):
            logger.info("link_relevance: inputs changed while processing %s", pub.id)
            return False
        return True

    def _judge(self, job: _PublicationJob, link: CodeLink, client: LlmClient,
               log: LlmLogStore, stop: threading.Event) -> None:
        pub = job.publication
        prompt = _build_prompt(pub.title, link.url, link.occurrences)
        failure = None
        try:
            with log.capture_failure(
                client, group=self.prepared.group, prompt=prompt,
                context={"publication_id": pub.id, "url": link.url},
            ):
                result = client.chat_json(prompt)
        except LlmConfigurationError as exc:
            job.provider_error = str(exc)
            stop.set()
            raise
        except (SubscriptionLimitError, CliUnusableError) as exc:
            failure = exc
            job.provider_error = str(exc)
            result = None
            stop.set()
        error = None
        if failure is not None:
            error = job.provider_error
        elif result is None:
            error = client.last_error if isinstance(client.last_error, str) else "no response"
        else:
            try:
                verdict, confidence, reason = _parse_verdict(result)
            except ValueError as exc:
                error = str(exc)
        if error is None:
            link.set_verdict(ClassificationStatus.CLASSIFIED, verdict, confidence, reason,
                             title_key=relevance_title_key(pub.title))
        elif failure is None:
            link.set_verdict(ClassificationStatus.FAILED)
        try:
            log.record(
                group=self.prepared.group,
                model=client.model,
                prompt=prompt,
                raw_response=client.last_response,
                parsed=result,
                usage=client.last_usage,
                error=error,
                context={"publication_id": pub.id, "url": link.url},
            )
        except Exception:
            if failure is None:
                raise
            logger.exception("link_relevance: could not log the provider error for %s", pub.id)
        if failure is not None:
            raise failure
        if error is not None:
            logger.warning("link_relevance: %s -> %s: %s (%s)", pub.id, link.url, error, client.model)
            return
        logger.info("link_relevance: %s -> %s: %s (confidence=%.2f) %s", pub.id, link.url,
                    "authors' own" if link.is_relevant is True else "not authors' own"
                    if link.is_relevant is False else "uncertain", link.llm_confidence, link.llm_reason or "")
