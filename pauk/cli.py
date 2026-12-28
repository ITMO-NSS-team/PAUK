from __future__ import annotations

import argparse
import logging
import signal
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pymongo.errors import ServerSelectionTimeoutError

from pauk.admin import cli as admin_cli
from pauk.jobs.locks import Busy
from pauk.logging import configure_logging
from pauk.pipeline.collect import Collector
from pauk.pipeline.enrich import Enricher
from pauk.pipeline.progress_record import ProgressRecord
from pauk.pipeline.runner import COLLECTION_LLM_STAGES, PipelineRunner
from pauk.pipeline.selectors import IdSelector, IdsFileSelector, PeriodSelector, WorkSelector
from pauk.pipeline.stages import ALL_STAGES, OPTIONAL_STAGES
from pauk.pipeline.stages.base import PreparedSelection
from pauk.rag import cli as rag_cli
from pauk.search import cli as search_cli
from pauk.settings import settings
from pauk.similarity.index import DEFAULT_MAX_TOKENS
from pauk.sources import OpenAlexClient
from pauk.sources.llm import (
    CliUnusableError,
    LlmConfigurationError,
    SubscriptionLimitError,
    check_providers,
    kill_running_clis,
    resume_clis,
)
from pauk.storage import PreparedStore, RawStore, ensure_indexes, get_mongo_client
from pauk.storage.naming import group_name, validate_group

logger = logging.getLogger("pauk.cli")

_LLM_COMMANDS = ("run", "enrich", "dedup")

def _selector(args):
    if args.record_id:
        return IdSelector(args.record_id)
    if args.ids_file:
        return IdsFileSelector(Path(args.ids_file))
    if args.date_from and args.date_to:
        return PeriodSelector(args.date_from, args.date_to)
    raise SystemExit("provide --id/--work, --ids-file/--works-file, or both --from and --to")

def _group(args) -> str:
    selector = _selector(args)
    return validate_group(
        group_name(
            work_id=selector.work_id if isinstance(selector, WorkSelector) else None,
            date_from=selector.date_from if isinstance(selector, PeriodSelector) else None,
            date_to=selector.date_to if isinstance(selector, PeriodSelector) else None,
            name=args.name,
        )
    )

def _selection_from_input(path: str, entity: str) -> PreparedSelection:
    ids = frozenset(
        line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()
    )
    return PreparedSelection(entity, ids)

def _log_result(action: str, group: str | None, result: dict) -> None:
    summary = ", ".join(f"{key}={value}" for key, value in result.items()) or "nothing to do"
    logger.info("%s: %s", f"{action} {group}" if group else action, summary)

@contextmanager
def _mongo_db() -> Generator[Any, None, None]:
    """Open a Mongo connection for one command, ensure indexes, close on exit."""
    mongo = get_mongo_client(settings)
    try:
        db = mongo[settings.mongo_db]
        ensure_indexes(db)
        yield db
    finally:
        mongo.close()

def _add_pipeline_parsers(sub: argparse._SubParsersAction) -> None:
    """Register the pipeline subcommands: run, collect, normalize, enrich, publish, dedup."""
    for name in ("run", "collect"):
        p = sub.add_parser(name)
        p.add_argument("--source", default="openalex")
        p.add_argument("--id", "--work", dest="record_id")
        p.add_argument("--ids-file", "--works-file", dest="ids_file")
        p.add_argument("--from", dest="date_from")
        p.add_argument("--to", dest="date_to")
        p.add_argument("--name")
    p = sub.add_parser("normalize")
    p.add_argument("--group", required=True)
    p.add_argument("--source", default="openalex")
    p = sub.add_parser("enrich")
    p.add_argument("stage", nargs="?", default="all")
    p.add_argument(
        "--force",
        action="store_true",
        help="reprocess rows whose stage already completed (e.g. after a fix)",
    )
    p.add_argument("--group", required=True)
    p.add_argument("--input", help="path to a file of ids (one per line) to scope this run to")
    p.add_argument(
        "--entity",
        choices=list(PreparedStore.COLLECTIONS),
        help="entity the --input ids belong to (required together with --input)",
    )
    p = sub.add_parser("publish")
    p.add_argument("target", choices=["graph"])
    p.add_argument("--group", required=True)
    p = sub.add_parser("dedup")
    p.add_argument(
        "target",
        choices=["graph"],
        help="deduplicate persons across every published group in the graph",
    )

def _snapshot_groups(value: str) -> list[str]:
    """`--only persons,repos` -> `["persons", "repos"]`, unknown names rejected by argparse."""
    from pauk.cache.export import SNAPSHOT_GROUPS

    groups = [part.strip() for part in value.split(",") if part.strip()]
    unknown = [group for group in groups if group not in SNAPSHOT_GROUPS]
    if unknown or not groups:
        raise argparse.ArgumentTypeError(f"unknown group(s) {unknown}, choose from: {', '.join(SNAPSHOT_GROUPS)}")
    return groups

def _add_cache_parsers(sub: argparse._SubParsersAction) -> None:
    """Register the Neo4j snapshot subcommands `cache export` and `cache inspect`."""
    p = sub.add_parser("cache")
    cache_sub = p.add_subparsers(dest="cache_command", required=True)
    p = cache_sub.add_parser("export", help="snapshot the graph from Neo4j to a file")
    p.add_argument("--output", type=Path, help="default: cache_dir/graph_snapshot_<date>.json")
    p.add_argument(
        "--only",
        type=_snapshot_groups,
        help="re-read only these comma-separated groups, the rest from the newest snapshot: "
        "persons, publications, repos, departments, organizations",
    )
    p = cache_sub.add_parser(
        "inspect",
        help="print table sizes / field stats / sample rows from a snapshot",
        usage="pauk cache inspect [-h] [path_to_snapshot] [--table TABLE] [--sample SAMPLE]",
    )
    p.add_argument(
        "snapshot",
        type=Path,
        nargs="?",
        default=None,
        metavar="path_to_snapshot",
        help="snapshot file (default: newest in cache_dir)",
    )

    p.add_argument(
        "--table",
        help="name of the table to inspect (run 'pauk cache inspect' with no flags to see the table names)",
    )
    p.add_argument(
        "--sample",
        type=int,
        default=0,
        help="print N sample rows from --table instead of its field stats",
    )

def _add_gui_parsers(sub: argparse._SubParsersAction) -> None:
    """Register `gui build`: snapshot -> layout -> JSON for the site (pauk/gui/web)."""
    p = sub.add_parser("gui")
    gui_sub = p.add_subparsers(dest="gui_command", required=True)
    p = gui_sub.add_parser("build", help="build the site data (layout + JSON) from a graph snapshot")
    p.add_argument("--cache", type=Path, help="snapshot file (default: newest in cache_dir)")
    p.add_argument("--out-dir", type=Path, help="public/ and private/ go inside it (default: gui_dir)")
    p.add_argument("--seed", type=int, default=42, help="ForceAtlas2 layout seed")
    p.add_argument("--similarity", type=Path, help="optional similarity neighbors manifest for this snapshot")
    p.add_argument("--similarity-edges", action="store_true", help="show similarity edges without changing coordinates")
    p.add_argument("--similarity-layout", action="store_true", help="include similarity edges and their weight in layout")

def _add_versions_parsers(sub: argparse._SubParsersAction) -> None:
    """Register version reports, links, and source-based splits of legacy folds."""
    p = sub.add_parser("versions")
    versions_sub = p.add_subparsers(dest="versions_command", required=True)
    p = versions_sub.add_parser("report", help="report candidate version pairs the dedup stage did not catch")
    p.add_argument("--output", type=Path, help="default: cache_dir/version_candidates_report.jsonl")
    p = versions_sub.add_parser("link", help="write candidate version pairs into the graph as IS_VERSION")
    p.add_argument("--llm", action="store_true",
                   help="ask the LLM about MEDIUM_FUZZY pairs no earlier run asked about")
    p.add_argument("--force", action="store_true", help="with --llm: ask again about every MEDIUM_FUZZY pair")
    p = versions_sub.add_parser(
        "split", help="restore legacy PublicationVersion records with distinct DOIs as separate nodes",
        description="Rebuild legacy folded publications from MongoDB raw sources. "
        "Dry run by default; --apply rebuilds prepared data and graph edges and may download PDFs or call an LLM.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="rebuild and write prepared rows and graph nodes")
    mode.add_argument("--dry-run", dest="apply", action="store_false", help="only validate and report (default)")
    p.set_defaults(apply=False)
    p.add_argument("--from-report", type=Path, help="repair or resume the pairs in this JSON report")
    p.add_argument("--report", type=Path, help="output JSON report (default: data_dir/reports/split-publication-versions.json)")

def _add_reports_parsers(sub: argparse._SubParsersAction) -> None:
    """Register `reports build`: OSA PDF reports on the snapshot's repositories, for the site."""
    from pauk.reports.settings import reports_settings

    p = sub.add_parser("reports")
    reports_sub = p.add_subparsers(dest="reports_command", required=True)
    p = reports_sub.add_parser("build", help="generate the missing OSA reports (uses the configured HTTP LLM provider)")
    p.add_argument("keys", nargs="*", help="repository ids to limit the run to (default: every repository)")
    p.add_argument("--cache", type=Path, help="snapshot file (default: newest in cache_dir)")
    p.add_argument("--force", action="store_true", help="regenerate reports that already exist")
    p.add_argument("--workers", type=int, default=reports_settings.workers, help="OSA runs in parallel")

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pauk")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_pipeline_parsers(sub)
    _add_cache_parsers(sub)
    similarity = sub.add_parser("similarity").add_subparsers(dest="similarity_command", required=True)
    collect = similarity.add_parser("collect", help="prepare repository README texts from a graph snapshot")
    collect.add_argument("--snapshot", type=Path, required=True)
    collect.add_argument("--out", type=Path, required=True)
    collect.add_argument("--refresh", action="store_true", help="refresh cached GitHub responses")
    index = similarity.add_parser("index", help="encode prepared repository texts into a dense index")
    index.add_argument("--corpus", type=Path, required=True, help="corpus directory or a versioned manifest")
    index.add_argument("--out", type=Path, required=True, help="index output directory")
    index.add_argument("--batch-size", type=int, default=8)
    index.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    neighbors = similarity.add_parser("neighbors", help="rank similar repositories from an embedding index")
    neighbors.add_argument("--index", type=Path, required=True)
    neighbors.add_argument("--out", type=Path, required=True)
    neighbors.add_argument("--top-k", type=int, required=True)
    neighbors.add_argument("--min-score", type=float, default=-1.0)
    neighbors.add_argument("--mutual", action="store_true", help="require each repository in the other's top-k")
    pool = similarity.add_parser("pool", help="prepare all new selected-profile pairs for blinded review")
    pool.add_argument("--corpus", type=Path, required=True)
    pool.add_argument("--index", type=Path, required=True)
    pool.add_argument("--graph", type=Path, required=True)
    pool.add_argument("--out", type=Path, required=True)
    score = similarity.add_parser("score", help="summarize a manually judged similarity pool")
    score.add_argument("--pool", type=Path, required=True)
    score.add_argument("--review", type=Path, required=True)
    score.add_argument("--out", type=Path, required=True)
    build = similarity.add_parser("build", help="build a map with Qwen3 repository embeddings")
    build.add_argument("--snapshot", type=Path, required=True)
    build.add_argument("--out", type=Path, required=True, help="new directory for neighbors, site data and build manifest")
    build.add_argument("--corpus", type=Path, help="reuse a verified corpus for this exact snapshot")
    build.add_argument("--index", type=Path, help="reuse a matching metadata-cleaned Qwen3 index; requires --corpus")
    build.add_argument("--batch-size", type=int, default=8)
    build.add_argument("--seed", type=int, default=42)
    build.add_argument("--refresh", action="store_true", help="refresh README responses when collecting a new corpus")
    _add_gui_parsers(sub)
    _add_versions_parsers(sub)
    _add_reports_parsers(sub)
    admin_cli.add_parser(sub)

    search_cli.add_parser(sub)
    rag_cli.add_parser(sub)
    return parser

def _cmd_run(args) -> None:
    with _mongo_db() as db:
        group = _group(args)
        with ProgressRecord(db, "run", group) as progress:
            result = PipelineRunner(settings, group, db)._run_after_preflight(
                _selector(args), on_stage=progress, source=args.source, check_cancel=progress.check_cancel,
            )
        _log_result("run", group, result)

def _cmd_collect(args) -> None:
    with _mongo_db() as db:
        if args.source != "openalex":
            raise SystemExit(f"collection is not implemented for source {args.source!r}")
        group = _group(args)
        count = Collector(
            OpenAlexClient(settings.request_timeout, settings.openalex_api_key,
                           requests_per_second=settings.openalex_rps), RawStore(db, group)
        ).collect(_selector(args))
        _log_result("collect", group, {"raw_works": count})

def _cmd_normalize(args) -> None:
    with _mongo_db() as db:
        group = validate_group(args.group)
        from pauk.ingest.normalizer import PublicationNormalizer

        result = PublicationNormalizer(RawStore(db, group), PreparedStore(db, group)).run(args.source)
        _log_result("normalize", group, result)

def _cmd_enrich(args, parser: argparse.ArgumentParser) -> None:
    # social_graph is not in ALL_STAGES (it runs by name only), so the check
    # has to know the optional ones too.
    known = {stage.name for stage in (*ALL_STAGES, *OPTIONAL_STAGES)}
    if args.stage != "all" and args.stage not in known:
        parser.error(f"unknown enrichment stage: {args.stage}")
    if bool(args.input) != bool(args.entity):
        parser.error("--input requires --entity (and vice versa)")
    with _mongo_db() as db:
        group = validate_group(args.group)
        selection = _selection_from_input(args.input, args.entity) if args.input else None
        command = f"enrich {args.stage}"
        with ProgressRecord(db, command, group) as progress:
            result = Enricher(PreparedStore(db, group), RawStore(db, group), settings).run(
                args.stage, selection, args.force, on_stage=progress, check_cancel=progress.check_cancel,
            )
        _log_result(command, group, result)

def _cmd_publish(args) -> None:
    from pauk.graph.load import load_jsonl_group

    with _mongo_db() as db:
        group = validate_group(args.group)
        load_jsonl_group(settings, db, group)
        logger.info("publish graph %s: done", group)

def _cmd_dedup() -> None:
    # args.target is always "graph" (argparse choices), so nothing branches on it.
    from pauk.graph.dedup import run_graph_dedup

    with _mongo_db() as db:
        _log_result("dedup graph", None, run_graph_dedup(settings, db))

def _cmd_cache_export(args) -> None:
    from pauk.cache import GraphSnapshotExporter

    path = GraphSnapshotExporter(settings).export(args.output, only=args.only)
    logger.info("cache export: %s", path)

def _cmd_cache_inspect(args, parser: argparse.ArgumentParser) -> None:
    from pauk.cache.graph_snapshot import latest_snapshot, read_snapshot
    from pauk.cache.inspect import describe_table, sample_rows, summarize

    path = args.snapshot or latest_snapshot(settings.cache_dir)
    logger.info("cache inspect: %s", path)
    graph = read_snapshot(path)
    if args.table is None:
        summarize(graph)
    elif args.table not in graph:
        parser.error(f"unknown table: {args.table!r}. Available: {', '.join(graph)}")
    elif args.sample:
        sample_rows(graph[args.table], args.sample)
    else:
        describe_table(graph[args.table], args.table)

def _cmd_cache(args, parser: argparse.ArgumentParser) -> None:
    if args.cache_command == "export":
        _cmd_cache_export(args)
    elif args.cache_command == "inspect":
        _cmd_cache_inspect(args, parser)
    else:
        parser.error(f"unknown cache command: {args.cache_command}")

def _cmd_gui(args, parser: argparse.ArgumentParser) -> None:
    if args.gui_command != "build":
        parser.error(f"unknown gui command: {args.gui_command}")
    from pauk.cache.graph_snapshot import latest_snapshot
    from pauk.gui.graph_builder.builder import write_site_data

    path = args.cache or latest_snapshot(settings.cache_dir)
    logger.info("gui build: %s", path)
    if args.similarity or args.similarity_layout or args.similarity_edges:
        write_site_data(path, args.out_dir or settings.gui_dir, args.seed, similarity=args.similarity,
                        similarity_layout=args.similarity_layout, similarity_edges=args.similarity_edges)
    else:
        write_site_data(path, args.out_dir or settings.gui_dir, args.seed)

def _cmd_versions(args) -> None:
    if args.versions_command == "split":
        from pauk.graph.version_split import run_version_split

        try:
            with _mongo_db() as db:
                result = run_version_split(
                    settings, db, apply=args.apply, from_report=args.from_report, report_path=args.report,
                )
        except ServerSelectionTimeoutError:
            raise SystemExit("versions split requires MongoDB with the original raw/prepared data; cannot connect") from None
        except (OSError, ValueError) as error:
            raise SystemExit(str(error)) from None
        _log_result("versions split", None, result)
        if result["split_failed"]:
            raise SystemExit("some publication families could not be rebuilt; see the split report")
        return
    if args.versions_command == "link":
        from pauk.graph.version_link import _link_after_preflight

        with _mongo_db() as db:
            _log_result("versions link", None, _link_after_preflight(settings, db, args.llm, args.force))
        return
    # Read-only against Neo4j: no Mongo connection, no lock. The journal path
    # is logged by run_version_report itself.
    from pauk.graph.version_candidates import run_version_report

    run_version_report(settings, args.output)

def _cmd_reports(args, parser: argparse.ArgumentParser) -> None:
    if args.reports_command != "build":
        parser.error(f"unknown reports command: {args.reports_command}")
    from pauk.cache.graph_snapshot import latest_snapshot
    from pauk.reports import ReportsBuilder

    path = args.cache or latest_snapshot(settings.cache_dir)
    logger.info("reports build: %s", path)
    try:
        result = ReportsBuilder(settings).build(
            path, keys=frozenset(args.keys), force=args.force, workers=args.workers
        )
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
    _log_result("reports build", None, result)
    if result["failed"]:
        raise SystemExit(f"{result['failed']} report(s) failed")

def _cmd_admin(args) -> None:
    # `schema` only prints the whitelists; it reaches neither database,
    # so it stays usable without one running.
    if args.admin_command == "schema":
        admin_cli.run(args, settings, None)
        return
    mongo = get_mongo_client(settings)
    try:
        db = mongo[settings.mongo_db]
        # A database that is simply not running is the most common way these
        # commands fail, and pymongo reports it as a thirty-second timeout
        # ending in a page of driver frames. Say what happened instead, before
        # anything prompts for a password that has nowhere to go.
        try:
            ensure_indexes(db)
        except ServerSelectionTimeoutError:
            raise SystemExit(
                f"cannot reach MongoDB at {settings.mongo_uri}.\n"
                "Start it, for example:\n"
                "  docker run -d --name pauk-mongo -p 27017:27017 "
                "-v pauk-mongo-data:/data/db mongo:7") from None
        admin_cli.run(args, settings, db)
    finally:
        mongo.close()

def _interrupt_on_termination() -> None:
    """Treat SIGTERM and a closed terminal as Ctrl-C.

    Subscription CLIs sit in their own process groups, so these signals do
    not reach them, and without an exception here nothing would kill them.
    """

    def interrupt(*_signal) -> None:
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        if (received := getattr(signal, name, None)) is not None:
            signal.signal(received, interrupt)


def _uses_llm(args) -> bool:
    """Include version judgments, but leave offline version linking unchanged."""
    return args.command in _LLM_COMMANDS or (
        args.command == "versions" and args.versions_command == "link" and args.llm
    )


def _requested_llm_stages(args) -> tuple[str, ...]:
    stages = COLLECTION_LLM_STAGES
    if args.command == "run":
        return stages
    if args.command == "dedup":
        return ("person_resolution",)
    if args.command == "enrich":
        if args.stage == "all":
            return stages
        stage = "person_resolution" if args.stage == "dedup" else args.stage
        return (stage,) if stage in stages else ()
    return ("versions",)


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    if _uses_llm(args) or (
        args.command == "versions" and args.versions_command == "split" and args.apply
    ):
        _interrupt_on_termination()
    try:
        _dispatch(args, parser)
    except KeyboardInterrupt:
        if _uses_llm(args):
            kill_running_clis()
            resume_clis()
        raise
    except LlmConfigurationError as error:
        raise SystemExit(str(error)) from None
    except Busy as error:
        # Something else holds the graph or the group. Waiting is the
        # answer, and a stack trace does not say so.
        raise SystemExit(str(error)) from None
    except SubscriptionLimitError as error:
        raise SystemExit(f"{error}\nRun the same command again after the limit resets.") from None
    except CliUnusableError as error:
        raise SystemExit(f"{error}\nFix the CLI, then run the same command again.") from None

def _dispatch(args, parser: argparse.ArgumentParser) -> None:
    if _uses_llm(args):
        try:
            check_providers(settings, stages=_requested_llm_stages(args), require_keys=True)
        except ValueError as error:
            parser.error(str(error))
    if args.command == "run":
        _cmd_run(args)
    elif args.command == "collect":
        _cmd_collect(args)
    elif args.command == "normalize":
        _cmd_normalize(args)
    elif args.command == "enrich":
        _cmd_enrich(args, parser)
    elif args.command == "publish":
        _cmd_publish(args)
    elif args.command == "search":
        search_cli.run(args, settings)
    elif args.command == "dedup":
        _cmd_dedup()
    elif args.command == "cache":
        _cmd_cache(args, parser)
    elif args.command == "similarity" and args.similarity_command == "build":
        from pauk.similarity.workflow import build_map
        from pauk.sources.github import GitHubClient

        client = GitHubClient(settings.request_timeout, settings.github_token) if args.corpus is None else None
        try:
            result = build_map(args.snapshot, args.out, corpus=args.corpus, index=args.index,
                               readme_cache=settings.cache_dir / "readmes", client=client,
                               batch_size=args.batch_size, seed=args.seed, refresh=args.refresh)
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(str(exc))
        finally:
            if client is not None:
                client.session.close()
        _log_result("similarity build", None, result)
    elif args.command == "similarity" and args.similarity_command == "score":
        from pauk.similarity.evaluation import score_pool

        try:
            result = score_pool(args.pool, args.review, args.out)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        _log_result("similarity score", None, result)
    elif args.command == "similarity" and args.similarity_command == "pool":
        from pauk.similarity.evaluation import create_pool

        try:
            result = create_pool(args.corpus, args.index, args.graph, args.out)
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(str(exc))
        _log_result("similarity pool", None, result)
    elif args.command == "similarity" and args.similarity_command == "neighbors":
        from pauk.similarity.neighbors import build_neighbors

        try:
            result = build_neighbors(args.index, args.out, top_k=args.top_k,
                                     min_score=args.min_score, mutual=args.mutual)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        _log_result("similarity neighbors", None, result)
    elif args.command == "similarity" and args.similarity_command == "index":
        from pauk.similarity.index import build_index

        try:
            result = build_index(args.corpus, args.out, batch_size=args.batch_size, max_tokens=args.max_tokens)
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(str(exc))
        _log_result("similarity index", None, result)
    elif args.command == "similarity":
        from pauk.similarity.corpus import collect
        from pauk.sources.github import GitHubClient

        client = GitHubClient(settings.request_timeout, settings.github_token)
        try:
            result = collect(args.snapshot, args.out, settings.cache_dir / "readmes", client, refresh=args.refresh)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        finally:
            client.session.close()
        _log_result("similarity collect", None, result)
    elif args.command == "gui":
        _cmd_gui(args, parser)
    elif args.command == "versions":
        _cmd_versions(args)
    elif args.command == "reports":
        _cmd_reports(args, parser)
    elif args.command == "rag":
        rag_cli.run(args, settings)
    elif args.command == "admin":
        _cmd_admin(args)
    else:
        parser.error(f"unknown command: {args.command}")

if __name__ == "__main__":
    main()
