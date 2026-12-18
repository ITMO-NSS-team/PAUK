"""Remove tracked automatic IMPLEMENTS claims without a classified positive link.

The fix in `repositories.py` stops new claims from appearing and refreshes the
ones it sees, but historical rows remain until that stage is rerun or this
repair removes them.

The rule is subtractive on purpose. An automatic publication id is dropped only when
*every* link from that publication to this repository was classified and none
has `is_relevant=true`. Both `false` and a classified `null` remove an old
claim, while `pending` and `failed` preserve it for a safe retry. Curated
claims and legacy claims without recorded provenance are kept.

Reads every group at once: a repository can be cited by publications in several
groups, so a per-group pass would judge a link absent merely because it belongs
to another group's rows.

Dry run by default. `--apply` edits the current prepared repository rows.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from pauk.models import ClassificationStatus, RepoLink, Repository
from pauk.models.processing import ProcessingStatus
from pauk.settings import settings
from pauk.storage import PreparedStore
from pauk.storage.mongo import get_mongo_client
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import RepositoryLookup

logger = logging.getLogger(__name__)


def unsupported_claims(db) -> dict[str, set[str]]:
    """Claims whose links were all classified and none confirmed authorship.

    A publication that links the same repository twice (once as a dependency, once
    as its own code) keeps the claim: one relevant link is enough.
    """
    lookup = RepositoryLookup.from_rows(db.repositories.find(
        {"url": {"$type": "string"}}, {"url": 1, "github_id": 1, "cited_urls": 1, "merged_ids": 1},
    ))
    assessed = {pub["_id"]: pub for pub in db.publications.find(
        {"_processing.link_relevance": {"$exists": True}}, {"title": 1, "_processing.link_relevance": 1},
    )}
    evidence: dict[str, dict[str, bool]] = defaultdict(dict)
    for row in db[PreparedStore.COLLECTIONS["repo_links"]].find({}, {"publication_id": 1, "links": 1}):
        publication = row.get("publication_id")
        if not publication:
            continue
        assessment = RepoLink.model_validate(row)
        pub = assessed.get(publication, {})
        state = (pub.get("_processing") or {}).get("link_relevance") or {}
        if state and (state.get("status") not in {ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED_EMPTY}
                      or (state.get("request_key") is not None
                          and state["request_key"] != assessment.relevance_key(pub.get("title")))):
            continue
        for link in assessment.links:
            github_id = link.repository_github_id
            ambiguous = github_id is None and (
                link.repository_candidate_github_id is not None or lookup.has_citation_conflict(link.url)
            )
            matches = (lookup.citation_matches(link.url) if ambiguous else lookup.matches(link.url, github_id))
            rejected = (not ambiguous and link.classification_status == ClassificationStatus.CLASSIFIED
                        and link.is_relevant is not True)
            for repo_id in matches:
                decisions = evidence[repo_id]
                decisions[publication] = decisions.get(publication, True) and rejected
    return {
        repo_id: {publication for publication, rejected in decisions.items() if rejected}
        for repo_id, decisions in evidence.items()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the removals (default: dry run)")
    parser.add_argument("--report", type=Path, default=Path("data/reports/repair-implements.json"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    client = get_mongo_client(settings)
    db = client[settings.mongo_db]
    changes: list[dict] = []
    skipped: list[str] = []
    complete = False
    try:
        drop = unsupported_claims(db)
        collection = db[PreparedStore.COLLECTIONS["repositories"]]
        identities = {}
        for doc in collection.find({}):
            stored = list(doc.get("publication_ids") or [])
            removable = set(drop.get(doc["_id"], ())).intersection(
                doc.get("automatic_publication_ids") or [],
            ).difference(doc.get("curated_publication_ids") or [])
            remove = [p for p in stored if p in removable]
            if remove:
                identities[doc["_id"]] = doc.get("github_id")
                changes.append({"id": doc["_id"], "url": doc.get("url"), "groups": doc.get("groups"),
                                "before": stored, "removed": remove,
                                "after": [p for p in stored if p not in set(remove)]})

        removed_total = sum(len(c["removed"]) for c in changes)
        emptied = sum(1 for c in changes if not c["after"])
        print(f"repositories touched: {len(changes)}")
        print(f"IMPLEMENTS claims removed: {removed_total}")
        print(f"repositories left with no IMPLEMENTS at all: {emptied}")
        for c in sorted(changes, key=lambda x: -len(x["removed"]))[:12]:
            print(f"  -{len(c['removed']):<3} {c['url']}")

        if args.apply:
            groups_written = set()
            written = 0
            for c in changes:
                doc = collection.find_one({"_id": c["id"]}) or {}
                groups = doc.get("groups") or []
                if not groups:
                    logger.warning("skipping %s: belongs to no group", c["id"])
                    skipped.append(c["id"])
                    continue
                group = min(groups)

                def drop(repo: Repository, expected=identities[c["id"]], removed=frozenset(c["removed"])) -> None:
                    if repo.github_id != expected:
                        raise PreparedRowMissing(repo.id)
                    repo.drop_automatic_claims(set(removed))

                try:
                    PreparedStore(db, group).modify_model("repositories", c["id"], Repository, drop, in_group=True)
                except PreparedRowMissing:
                    logger.warning("skipping %s: repository changed during repair", c["id"])
                else:
                    groups_written.add(group)
                    written += 1
            print(f"\napplied to {written} repositories across {len(groups_written)} group(s)")
            if skipped:
                print(f"skipped {len(skipped)} repository(ies) belonging to no group; "
                      f"see {args.report}")
        else:
            print("\ndry run — nothing written; pass --apply")
        complete = True
    finally:
        client.close()
        # In the finally, not after it: under --apply the Mongo writes are already
        # made by the time anything downstream can fail, and a run that changed
        # the database without recording what it changed cannot be recovered.
        # `complete` says whether the walk finished, so a partial report cannot be
        # read as a whole one.
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(
            {"created_at": datetime.now(UTC).isoformat(), "applied": args.apply,
             "complete": complete, "skipped_no_group": skipped, "changes": changes},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
