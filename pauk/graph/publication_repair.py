"""Publish a rebuilt publication family and reconcile just its incident edges."""

from collections import defaultdict

from pauk.graph.client import chunked, resolve_folded_id
from pauk.graph.extract import NODE_REGISTRY, extract_node, extract_relationships, person_spec
from pauk.graph.jsonl_loader import _repository_write_levels, extract_repo_links, resolve_repo_link_targets
from pauk.graph.mutations import RELATIONSHIPS, as_stored
from pauk.graph.overrides import (
    DELETE,
    LINK,
    active_decision_query,
    inherited_mention_is_claimed,
    mention_endpoint_id,
    override_id,
    promoted_mention_repository,
    tombstoned_ids,
)
from pauk.graph.version_link import REL_TYPE, reconcile_version_pair
from pauk.models import Repository
from pauk.storage import review
from pauk.urls import RepositoryLookup, repository_citation

_REBUILT_RELATIONS = {"AUTHORED", "PRODUCED_BY", "MENTIONS_LINK", "IMPLEMENTS"}
_MENTION_FIELDS = (
    "context", "page_number", "pdf_id", "context_source", "reference_label",
    "url_ambiguous", "candidate_urls", "availability",
)
_AUTHORED_FIELDS = ("position", "affiliation", "affiliation_source", "is_corresponding")


def _incident(client, publication_ids):
    result = {}
    for work_id in sorted(publication_ids):
        for edge in client.fetch_node_relationships("Publication", work_id):
            for label in edge["labels"]:
                triple = (("Publication", edge["type"], label) if edge["outgoing"]
                          else (label, edge["type"], "Publication"))
                match = RELATIONSHIPS.get(triple)
                if match is None:
                    continue
                other_id = edge["other_id"]
                if edge["outgoing"] and match != "id":
                    other_id = edge["other_props"].get(match)
                if other_id is not None:
                    src, tgt = (work_id, other_id) if edge["outgoing"] else (other_id, work_id)
                    result[(*triple, src, tgt)] = edge["relationship_props"]
    return result


def known_version_pairs(client, db, work_ids, original_pairs):
    pairs = {tuple(sorted(pair)) for pair in original_pairs}
    edges = {
        (src, tgt): {key: value for key, value in props.items() if key not in ("created_at", "updated_at")}
        for (_, rel, _, src, tgt), props in _incident(client, work_ids).items()
        if rel == REL_TYPE and src != tgt
    }
    pairs.update(tuple(sorted(pair)) for pair in edges)
    for row in db[review.COLLECTION].find({"kind": review.PUB_VERSION, "members": {"$in": sorted(work_ids)}}):
        if len(set(row["members"])) == 2:
            pairs.add(tuple(sorted(row["members"])))
    for row in _manual_relationships(db, work_ids):
        if row["rel_type"] == REL_TYPE and row["src_id"] != row["target_id"]:
            pairs.add(tuple(sorted((row["src_id"], row["target_id"]))))
    return sorted(pairs), edges


def _manual_relationships(db, ids):
    rows = db.graph_overrides.find({
        "kind": "rel", **active_decision_query(db),
        "$or": [
            {"src_label": "Publication", "src_id": {"$in": sorted(ids)}},
            {"tgt_label": "Publication", "target_id": {"$in": sorted(ids)}},
        ],
    })
    for row in rows:
        if row.get("mention_repository_keys") and row["op"] == LINK:
            for key in row["mention_repository_keys"]:
                yield row if key == row["target_id"] else {**row, "mention_repository_id": key}
        else:
            yield row


def _repository_repairs(client, db, rows):
    """Resolve graph identities and schedule URL moves before writing any nodes."""
    if not rows:
        return []
    published = client.fetch_repository_references()
    repairs = []
    writes = {}
    for row in rows:
        key, github_id = row["id"], row.get("github_id")
        before = client.fetch_node_properties("Repository", key)
        if before is None:
            canonical = resolve_folded_id(client, "Repository", key)
            if canonical != key:
                survivor = client.fetch_node_properties("Repository", canonical)
                if github_id is None or not survivor or survivor.get("github_id") in (None, github_id):
                    key, before = canonical, survivor
        manual = db.graph_overrides.find_one({"_id": override_id("Repository", key), "active": True}) or {}
        repairs.append((row, (key, before, manual)))
        if manual.get("op") == DELETE:
            continue
        if github_id is not None and before and before.get("github_id") not in (None, github_id):
            raise ValueError(f"Repository {key} has a different GitHub ID in Neo4j")
        fields = as_stored(manual.get("fields") or {})
        url = fields.get("url", row["url"])
        if before is None or (row.get("keep_id_on_rename") and github_id is not None
                              and url is not None and before.get("url") != url):
            if not url or (key in writes and writes[key]["url"] != url):
                raise ValueError(f"Invalid URL move for repository {key}")
            writes[key] = {"id": key, "url": url, "github_id": github_id}
    levels = _repository_write_levels(writes.values(), published)
    if blocked := writes.keys() - levels.keys():
        raise ValueError(f"Blocked repository URL moves: {', '.join(sorted(blocked))}")
    return sorted(repairs, key=lambda repair: levels.get(repair[1][0], -1))


def plan_repository_repairs(client, db, scratch):
    """Check that the staged repository addresses can be written to the live graph."""
    rows = [change["row"] for change in scratch.changes.find({"entity": "repositories"}).sort("_id", 1)]
    return _repository_repairs(client, db, rows)


def _repair_nodes(client, db, rows, repository_repairs=()):
    references = {}
    persons = {}
    repositories = {}
    skipped = set()
    created = []
    for entity, spec_name in (("organizations", "organization"), ("departments", "department"),
                              ("persons", "itmo_person"), ("github_profiles", "github_profile"),
                              ("repositories", "repository"), ("publications", "publication")):
        entries = repository_repairs if entity == "repositories" else ((row, None) for row in rows.get(entity, ()))
        for row, repair in entries:
            spec = person_spec(row) if entity == "persons" else NODE_REGISTRY[spec_name]
            label, (work_id, props) = extract_node(row, spec)
            if label == "Person":
                work_id = resolve_folded_id(client, label, work_id)
            github_id = row.get("github_id")
            if repair is not None:
                work_id, before, manual = repair
            else:
                before = client.fetch_node_properties(label, work_id)
                manual = db.graph_overrides.find_one({"_id": override_id(label, work_id), "active": True}) or {}
            manual_fields = as_stored(manual.get("fields") or {})
            if manual.get("op") == DELETE:
                skipped.add((label, work_id))
                continue
            if label == "Publication":
                props = {**dict.fromkeys(spec.prop_fields), **props, **manual_fields}
                if before is None or any(before.get(key) != value for key, value in props.items()):
                    client.upsert_nodes_batch(label, [(work_id, props)])
            elif before is None:
                props.update(manual_fields)
                if label in {"Department", "Repository"}:
                    created.append((work_id, row, spec))
                if label == "Person":
                    client.upsert_person_nodes_batch([(work_id, props)])
                else:
                    client.upsert_nodes_batch(label, [(work_id, props)])
            elif label == "Repository" and row.get("keep_id_on_rename") and github_id is not None:
                url = manual_fields.get("url", row["url"])
                if url is not None and before.get("url") != url:
                    address = {"url": url, "name": manual_fields.get("name", row["name"]), "github_id": github_id}
                    client.upsert_nodes_batch(label, [(work_id, address)])
                    before = {**before, **address}
            if label == "Person":
                persons[row["id"]] = work_id
            if label == "Repository":
                repositories[row["id"]] = work_id
                live = before or props
                previous = references.get(work_id, {})
                references[work_id] = {
                    "id": work_id, "url": live["url"], "github_id": live.get("github_id") or row.get("github_id"),
                    "cited_urls": [*(previous.get("cited_urls") or ()), *(live.get("cited_urls") or ()),
                                   row["url"], *(row.get("cited_urls") or ())],
                    "merged_ids": [*(previous.get("merged_ids") or ()), *(live.get("merged_ids") or ()),
                                   row["id"], *(row.get("merged_ids") or ())],
                }
    for node_id, row, spec in created:
        for (src, tgt, rel, match), edges in extract_relationships(row, spec).items():
            if rel not in {"PART_OF", "OWNED_BY"}:
                continue
            for _, key, props in edges:
                if (tgt, key) not in skipped:
                    client.upsert_relationships_batch(src, tgt, rel, [(node_id, key, props)], tgt_match_prop=match)
    return persons, repositories, references, skipped


def _prepared_edges(client, db, rows, targets, persons, repositories, lookup, references, skipped):
    desired = {}
    for row in rows["persons"]:
        if row["id"] not in persons:
            continue
        auth = {**row, "authored": [item for item in row["authored"] if item["publication_id"] in targets]}
        for (_, target, rel, _), edges in extract_relationships(auth, person_spec(row)).items():
            if rel != "AUTHORED":
                continue
            for person, work, props in edges:
                key = ("Person", rel, target, persons[person], work)
                old = desired.get(key)
                if old is not None:
                    props = {**old, "is_corresponding": old["is_corresponding"] or props["is_corresponding"]}
                desired[key] = {**dict.fromkeys(_AUTHORED_FIELDS), **props}
    for row in rows["publications"]:
        for department in row.get("department_ids") or []:
            if ("Department", department) not in skipped:
                desired["Publication", "PRODUCED_BY", "Department", row["id"], department] = {}
    automatic_claims = defaultdict(set)
    for row in rows["repositories"]:
        if row["id"] in repositories:
            for work in row.get("automatic_publication_ids") or ():
                automatic_claims[work].add(repositories[row["id"]])
    approved, pending = {}, set()
    deleted_candidates = tombstoned_ids(db, "LinkCandidate")
    for row in rows["repo_links"]:
        work = row["publication_id"]
        citations, unresolved = resolve_repo_link_targets(row, lookup, references, automatic_claims[work])
        nodes, repos, candidates, _ = extract_repo_links(
            row, {key: references[repo_id]["url"] for key, repo_id in citations.items()},
            dropped_candidates=deleted_candidates | unresolved, synchronize_relevance=True,
        )
        approved[work] = {repo_id for _, url, props in repos if props.get("is_relevant") is True
                          for repo_id in lookup.matches(url)}
        if unresolved or any(
            link.get("repository_github_id") is not None and link.get("is_relevant") is True
            and repository_citation(link["url"], link["repository_github_id"]) not in citations
            for link in row.get("links") or ()
        ):
            pending.add(work)
        for node_id, props in nodes:
            before = client.fetch_node_properties("LinkCandidate", node_id)
            if before is None:
                client.upsert_nodes_batch("LinkCandidate", [(node_id, props)])
        for target, edges in (("Repository", repos), ("LinkCandidate", candidates)):
            for src, tgt, props in edges:
                desired["Publication", "MENTIONS_LINK", target, src, tgt] = {
                    **dict.fromkeys(_MENTION_FIELDS), **props,
                }
    for row in rows["repositories"]:
        if row["id"] not in repositories:
            continue
        repo = Repository.model_validate(row)
        repo_id = repositories[repo.id]
        protected = repo.protected_publication_claims()
        for work in set(repo.publication_ids) & targets:
            if work in protected or (work not in pending and repo_id in approved.get(work, ())):
                desired["Repository", "IMPLEMENTS", "Publication", repo_id, work] = {}
    return desired, pending


def _sync_edges(client, current, desired):
    removals = defaultdict(list)
    additions = defaultdict(list)
    updates = defaultdict(list)
    for key in sorted(current.keys() - desired.keys()):
        src_label, rel, tgt_label, src, tgt = key
        removals[src_label, tgt_label, rel, RELATIONSHIPS[key[:3]]].append((src, tgt))
    for key, props in sorted(desired.items()):
        src_label, rel, tgt_label, src, tgt = key
        batch = (src_label, tgt_label, rel, RELATIONSHIPS[key[:3]])
        if key not in current:
            additions[batch].append((src, tgt, props))
        elif any(current[key].get(name) != value for name, value in props.items()):
            updates[batch].append((src, tgt, props))
    for operation, batches in ((client.upsert_relationships_batch, additions),
                               (client.set_relationship_properties_batch, updates),
                               (client.delete_relationships_batch, removals)):
        for (src, tgt, rel, match), batch in batches.items():
            for chunk in chunked(batch):
                matched = operation(src, tgt, rel, chunk, tgt_match_prop=match)
                if batches is not removals and matched < len(chunk):
                    raise RuntimeError(f"Could only write {matched}/{len(chunk)} {rel} edges")


def apply_graph_repair(client, db, scratch, targets, aliases, original_pairs, version_pairs, history, *,
                       repository_repairs=None):
    rows = defaultdict(list)
    for change in scratch.changes.find().sort("_id", 1):
        if change["entity"] in {"publications", "repo_links"} and change["key"] not in targets:
            continue
        rows[change["entity"]].append(change["row"])
    if repository_repairs is None:
        repository_repairs = _repository_repairs(client, db, rows.get("repositories"))
    persons, repositories, references, skipped = _repair_nodes(client, db, rows, repository_repairs)
    lookup = RepositoryLookup.from_rows(references.values())
    # A fold may have existed only in prepared data when the repair started.
    live_aliases = [(alias, survivor) for alias, survivor in aliases.items()
                    if client.fetch_node_properties("Publication", alias) is not None]
    if live_aliases:
        client.merge_publication_nodes_batch(live_aliases)
        _repair_nodes(client, db, {"publications": rows["publications"]})
    current = {key: props for key, props in _incident(client, targets).items() if key[1] in _REBUILT_RELATIONS}
    desired, pending = _prepared_edges(client, db, rows, targets, persons, repositories, lookup, references, skipped)
    for key, props in current.items():
        _, rel, _, src, tgt = key
        if (rel == "MENTIONS_LINK" and src in pending) or (rel == "IMPLEMENTS" and tgt in pending):
            desired[key] = props
    old_parents = {work_id: survivor for survivor, work_id in original_pairs}
    prior_aliases = {**aliases, **old_parents}
    deleted = set()
    for row in _manual_relationships(db, targets | aliases.keys()):
        sl, rel, tl = (row[key] for key in ("src_label", "rel_type", "tgt_label"))
        if rel not in _REBUILT_RELATIONS:
            continue
        src, tgt = row["src_id"], row["target_id"]
        if sl == "Person":
            src = resolve_folded_id(client, sl, src)
        elif sl == "Repository":
            src = repositories.get(src) or resolve_folded_id(client, sl, src)
        if repo_id := row.get("mention_repository_id"):
            repo = mention_endpoint_id(client, "Repository", repositories.get(repo_id, repo_id))
            props = references.get(repo) or client.fetch_node_properties("Repository", repo)
            if not props or not props.get("url"):
                continue
            if row["op"] == DELETE and inherited_mention_is_claimed(client, db, row, aliases.get(src, src), repo):
                continue
            tgt = props["url"]
        elif tl == "Repository":
            matches = lookup.matches(tgt)
            if len(matches) == 1:
                tgt = references[next(iter(matches))]["url"]
            elif not matches and row["op"] == LINK:
                owner = promoted_mention_repository(client, tgt)
                if owner and owner.get("url"):
                    tgt = owner["url"]
        key = (sl, rel, tl, aliases.get(src, src) if sl == "Publication" else src,
               aliases.get(tgt, tgt) if tl == "Publication" else tgt)
        if row["op"] == DELETE:
            deleted.add(key)
        if row["op"] == LINK:
            if tl == "LinkCandidate" and key not in current:
                promoted = promoted_mention_repository(client, tgt)
                if promoted and promoted.get("url"):
                    promoted_key = (sl, rel, "Repository", key[3], promoted["url"])
                    if promoted_key in current:
                        desired.setdefault(promoted_key, current[promoted_key])
            old_key = (sl, rel, tl, prior_aliases.get(src, src) if sl == "Publication" else src,
                       prior_aliases.get(tgt, tgt) if tl == "Publication" else tgt)
            if key in current or old_key in current:
                desired.setdefault(key, current[key] if key in current else current[old_key])
    _sync_edges(client, current, {key: props for key, props in desired.items() if key not in deleted})
    previous_by_pair = defaultdict(dict)
    for a, b in version_pairs:
        src = resolve_folded_id(client, "Publication", a)
        tgt = resolve_folded_id(client, "Publication", b)
        if src == tgt:
            continue
        previous = previous_by_pair[tuple(sorted((src, tgt)))]
        for original, direction in (((a, b), (src, tgt)), ((b, a), (tgt, src))):
            old = tuple(prior_aliases.get(key, key) for key in original)
            if old != direction and old in history:
                previous[direction] = history[old]
    for pair, previous in previous_by_pair.items():
        reconcile_version_pair(client, db, pair, record_question=True, previous=previous)
