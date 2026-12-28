from __future__ import annotations

from collections.abc import Callable

from pymongo.database import Database

from pauk.jobs.locks import held
from pauk.pipeline.collect import Collector
from pauk.pipeline.enrich import Enricher, OnStage
from pauk.pipeline.selectors import PeriodSelector, WorkSelector, WorksFileSelector
from pauk.settings import Settings
from pauk.sources import OpenAlexClient
from pauk.sources.llm import check_providers
from pauk.storage import PreparedStore, RawStore

COLLECTION_LLM_STAGES = ("link_relevance", "author_names", "person_resolution")


class PipelineRunner:
    def __init__(self, config: Settings, group: str, mongo_db: Database) -> None:
        self.config = config
        self.group = group
        self.db = mongo_db
        self.raw = RawStore(mongo_db, group)
        self.prepared = PreparedStore(mongo_db, group)

    def run(self, selector: WorkSelector | PeriodSelector | WorksFileSelector,
            on_stage: OnStage | None = None, source: str = "openalex", *,
            check_cancel: Callable[[], None] | None = None) -> dict[str, int]:
        """Collect, normalize and enrich one group.

        Holds the group for the whole run. Every stage reads its group's
        full working set and writes it back, so two runs over the same
        group overwrite each other's rows, the same reason publishing
        holds the graph.

        Raises:
            Busy: Another run is already working on this group.
        """
        check_providers(self.config, stages=COLLECTION_LLM_STAGES, require_keys=True)
        return self._run_after_preflight(selector, on_stage, source, check_cancel=check_cancel)

    def _run_after_preflight(self, selector: WorkSelector | PeriodSelector | WorksFileSelector,
                             on_stage: OnStage | None = None, source: str = "openalex", *,
                             check_cancel: Callable[[], None] | None = None) -> dict[str, int]:
        """Run under the group lock after the entry point has checked providers."""
        with held(self.db, f"group:{self.group}"):
            return self._run(selector, on_stage, source, check_cancel=check_cancel)

    def _run(self, selector: WorkSelector | PeriodSelector | WorksFileSelector,
             on_stage: OnStage | None = None, source: str = "openalex", *,
             check_cancel: Callable[[], None] | None = None) -> dict[str, int]:
        if source != "openalex":
            raise ValueError(f"collection is not implemented for source {source!r}")
        client = OpenAlexClient(
            self.config.request_timeout,
            self.config.openalex_api_key,
            requests_per_second=self.config.openalex_rps,
        )
        if on_stage is not None:
            on_stage("выгрузка из OpenAlex", 0, 0)
        count = Collector(client, self.raw).collect(selector)
        result = {"raw_works": count}
        if on_stage is not None:
            on_stage("разбор выгруженного", 0, 0)
        from pauk.ingest.normalizer import PublicationNormalizer

        result.update(PublicationNormalizer(self.raw, self.prepared).run(source))
        result.update(Enricher(self.prepared, self.raw, self.config).run(
            on_stage=on_stage, check_cancel=check_cancel,
        ))
        return result
