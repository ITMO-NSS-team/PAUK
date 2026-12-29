from datetime import datetime, timedelta

from pauk.graph.client import (
    MEMBERSHIP_FIELDS,
    _merge_duplicate_properties,
    _person_membership_update,
    _preserve_merged_person_lists,
)
from pauk.graph.implementation_code import repository_code_urls
from pauk.graph.implementation_edits import (
    ImplementationChange,
    ImplementationSnapshot,
    implementation_edge_properties,
    updated_implementation_fields,
)
from pauk.graph.mutations import (
    RELATIONSHIPS,
    NotFound,
    VersionConflict,
)


class FakeGraph:
    """An in-memory stand-in for Neo4jClient.

    Mirrors the parts manual edits rely on, including the `updated_at` the
    real client stamps on every write (the optimistic check is built on it).
    Kept level with the real client on purpose: a behaviour the client gains
    belongs here too.
    """

    def __init__(self):
        self.nodes: dict[tuple[str, str], dict] = {}
        self.relationships: dict[tuple[str, str, str, str, str], dict] = {}
        self.clock = 0
        self.calls: list[str] = []

    def _tick(self) -> str:
        self.clock += 1
        return (datetime(2026, 8, 14, 10) + timedelta(seconds=self.clock)).isoformat()

    def add(self, label: str, node_id: str, **props):
        self.nodes[(label, node_id)] = {"id": node_id, "updated_at": self._tick(), **props}

    def fetch_node_properties(self, label, node_id):
        found = self.nodes.get((label, node_id))
        return dict(found) if found else None

    def fetch_repositories_by_url_path(self, path_fragment):
        needle = path_fragment.lower()
        found = []
        for (node_label, _node_id), props in sorted(self.nodes.items()):
            if node_label != "Repository":
                continue
            candidates = [props.get("url"), *(props.get("cited_urls") or [])]
            if any(isinstance(candidate, str) and needle in candidate.lower() for candidate in candidates):
                found.append(dict(props))
        return found

    def upsert_nodes_batch(self, labels, nodes):
        self.calls.append("upsert_nodes_batch")
        label = labels if isinstance(labels, str) else ":".join(labels)
        for node_id, props in nodes:
            row = self.nodes.setdefault((label, node_id), {"id": node_id})
            row.update({k: v for k, v in props.items()
                        if k not in ("id", "created_at", "updated_at")})
            row["updated_at"] = self._tick()

    def update_node_properties(self, label, node_id, properties, expected_updated_at=None):
        row = self.nodes.get((label, node_id))
        if row is None:
            return None, None
        before = dict(row)
        if expected_updated_at is not None and str(before.get("updated_at")) != str(expected_updated_at):
            return before, None
        self.upsert_nodes_batch(label, [(node_id, properties)])
        return before, dict(self.nodes[label, node_id])

    def _implementation_snapshot(
        self, key: tuple[str, str, str, str, str],
    ) -> ImplementationSnapshot:
        publication = self.fetch_node_properties("Publication", key[-1])
        if publication is None or ("Repository", key[-2]) not in self.nodes:
            raise NotFound("Publication or Repository no longer exists")
        edge = self.relationships.get(key)
        return ImplementationSnapshot(publication, dict(edge) if edge is not None else None)

    def _write_implementation(
        self,
        key: tuple[str, str, str, str, str],
        before: ImplementationSnapshot,
        edge: dict | None,
        fields: dict,
    ) -> ImplementationChange:
        if edge is None:
            self.relationships.pop(key, None)
        else:
            self.relationships[key] = dict(edge)
        publication = self.nodes["Publication", key[-1]]
        if any(publication.get(name) != value for name, value in fields.items()):
            for name, value in fields.items():
                if value is None:
                    publication.pop(name, None)
                else:
                    publication[name] = value
            publication["updated_at"] = self._tick()
        return ImplementationChange(before, self._implementation_snapshot(key))

    def edit_implementation(
        self, repository_id: str, publication_id: str, *, linked: bool,
        mutate_edge: bool = True, edge_props: dict | None = None,
    ) -> ImplementationChange:
        """Apply the same field projection as the transactional graph client."""
        key = ("Repository", "IMPLEMENTS", "Publication", repository_id, publication_id)
        before = self._implementation_snapshot(key)
        if not mutate_edge and linked != (before.edge is not None):
            return ImplementationChange(before, before)
        others = {
            src: self.nodes["Repository", src]
            for src_label, rel_type, tgt_label, src, tgt in self.relationships
            if (src_label, rel_type, tgt_label, tgt) == ("Repository", "IMPLEMENTS", "Publication", publication_id)
            and src != repository_id
        }
        ambiguous_urls = [
            url for (label, node_id), props in self.nodes.items() if label == "Repository" and node_id != repository_id
            for url in repository_code_urls(props)
        ]
        fields = updated_implementation_fields(
            before.publication, self.nodes["Repository", repository_id], others.values(),
            linked=linked, ambiguous_urls=ambiguous_urls,
        )
        edge = implementation_edge_properties(before.edge, edge_props) if linked else None
        return self._write_implementation(key, before, edge, fields)

    def rollback_implementation(
        self, repository_id: str, publication_id: str, change: ImplementationChange,
    ) -> ImplementationChange:
        """Restore the fake graph only if the applied edit still owns the state."""
        if not change.changed:
            return change
        key = ("Repository", "IMPLEMENTS", "Publication", repository_id, publication_id)
        before = self._implementation_snapshot(key)
        if before != change.after:
            raise VersionConflict("Publication or implementation changed after the decision")
        fields = {name: change.before.publication.get(name) for name in ("code_url", "has_code")}
        return self._write_implementation(key, before, change.before.edge, fields)

    def delete_nodes_batch(self, label, ids, detach=True):
        self.calls.append("delete_nodes_batch")
        removed = 0
        for node_id in ids:
            props = self.nodes.get((label, node_id), {})
            attached = []
            for key in self.relationships:
                src_label, rel_type, tgt_label, src_id, tgt_id = key
                match_prop = RELATIONSHIPS.get((src_label, rel_type, tgt_label), "id")
                target = node_id if match_prop == "id" else props.get(match_prop)
                if ((src_label == label and src_id == node_id)
                        or (tgt_label == label and tgt_id == target)):
                    attached.append(key)
            if attached and not detach:
                continue
            if self.nodes.pop((label, node_id), None) is not None:
                removed += 1
                for key in attached:
                    self.relationships.pop(key, None)
        return removed

    def upsert_relationships_batch(self, src_label, tgt_label, rel_type, relationships,
                                   tgt_match_prop="id"):
        self.calls.append("upsert_relationships_batch")
        matched = 0
        batch = []
        authored = {}
        for src_id, tgt_id, props in relationships:
            key = (src_id, tgt_id)
            if rel_type == "AUTHORED" and key in authored:
                row = authored[key]
                previous = row[2].get("is_corresponding")
                incoming = props.get("is_corresponding")
                row[2].update(props)
                if previous is not None or incoming is not None:
                    row[2]["is_corresponding"] = bool(previous or incoming)
                row[3] += 1
            else:
                row = [src_id, tgt_id, dict(props), 1]
                batch.append(row)
                if rel_type == "AUTHORED":
                    authored[key] = row
        for src_id, tgt_id, props, input_count in batch:
            target_exists = any(
                key[0] == tgt_label and value.get(tgt_match_prop) == tgt_id
                for key, value in self.nodes.items())
            if (src_label, src_id) not in self.nodes or not target_exists:
                continue
            key = (src_label, rel_type, tgt_label, src_id, tgt_id)
            edge = self.relationships.setdefault(key, {})
            previous = edge.get("is_corresponding")
            preserve = bool(
                self.nodes[(src_label, src_id)].get("merged_ids")
                or self.nodes.get((tgt_label, tgt_id), {}).get("merged_ids")
            )
            for field, value in props.items():
                if value is None:
                    edge.pop(field, None)
                else:
                    edge[field] = value
            if rel_type == "AUTHORED" and preserve and (previous is not None or props.get("is_corresponding") is not None):
                edge["is_corresponding"] = bool(previous or props.get("is_corresponding"))
            matched += input_count
        return matched

    def set_relationship_properties_batch(self, src_label, tgt_label, rel_type, relationships,
                                         tgt_match_prop="id"):
        matched = 0
        for src, tgt, props in relationships:
            edge = self.relationships.get((src_label, rel_type, tgt_label, src, tgt))
            if edge is not None:
                for field, value in props.items():
                    if value is None:
                        edge.pop(field, None)
                    else:
                        edge[field] = value
                matched += 1
        return matched

    def delete_relationships_batch(self, src_label, tgt_label, rel_type, pairs,
                                   tgt_match_prop="id"):
        self.calls.append("delete_relationships_batch")
        removed = 0
        for src_id, tgt_id in pairs:
            if self.relationships.pop((src_label, rel_type, tgt_label, src_id, tgt_id), None) is not None:
                removed += 1
        return removed

    def merge_person_nodes_batch(self, merges):
        """Fold duplicates, moving their edges the way the real client does.

        The survivor also takes over the fields it had none of, through the real
        client's own rule: undoing a fold is mostly about giving those back.
        """
        self.calls.append("merge_person_nodes_batch")
        removed = 0
        for duplicate_id, canonical_id in merges:
            duplicate = self.nodes.get(("Person", duplicate_id))
            canonical = self.nodes.get(("Person", canonical_id))
            if duplicate is not None and canonical is not None:
                canonical.update(_merge_duplicate_properties("Person", canonical, duplicate))
                canonical["merged_ids"] = list(dict.fromkeys(
                    alias for alias in [*(canonical.get("merged_ids") or []), duplicate_id]
                    if alias != canonical_id
                ))
            if self.nodes.pop(("Person", duplicate_id), None) is None:
                continue
            removed += 1
            for key in list(self.relationships):
                src_label, rel_type, tgt_label, src_id, tgt_id = key
                if src_label == "Person" and src_id == duplicate_id:
                    props = self.relationships.pop(key)
                    self.relationships.setdefault(
                        (src_label, rel_type, tgt_label, canonical_id, tgt_id), props)
                elif tgt_label == "Person" and tgt_id == duplicate_id:
                    props = self.relationships.pop(key)
                    self.relationships.setdefault(
                        (src_label, rel_type, tgt_label, src_id, canonical_id), props)
        return removed

    # The rest of the loader's surface, so load_prepared_rows can run
    # against this fake end to end.

    def upsert_person_nodes_batch(self, nodes):
        """Apply the client's evidence-aware membership and merged-list rules."""
        self.calls.append("upsert_person_nodes_batch")
        for node_id, props in nodes:
            existing = self.nodes.get(("Person", node_id), {})
            membership = _person_membership_update(existing, props, node_id)
            clean = _preserve_merged_person_lists(existing, props)
            clean = {key: value for key, value in clean.items() if key not in MEMBERSHIP_FIELDS}
            clean.update(membership)
            self.upsert_nodes_batch("Person", [(node_id, clean)])

    def merge_publication_nodes_batch(self, merges):
        self.calls.append("merge_publication_nodes_batch")
        return 0

    def merge_repository_nodes_batch(self, merges):
        self.calls.append("merge_repository_nodes_batch")
        return 0

    def promote_link_candidates_batch(self, candidates):
        self.calls.append("promote_link_candidates_batch")

    def fetch_node_ids(self, label):
        return {node_id for (node_label, node_id) in self.nodes if node_label == label}

    def fetch_relationship_pairs(self, src_label, rel_type, tgt_label, tgt_match_prop="id"):
        """Edges of one triple, the way the real query reports them.

        Both ends have to exist: the real query is a MATCH on two nodes.
        """
        def node(label, match_value):
            for (node_label, node_id), props in self.nodes.items():
                if node_label != label:
                    continue
                if match_value == (node_id if tgt_match_prop == "id"
                                   else props.get(tgt_match_prop)):
                    return True
            return False

        return {
            (src_id, tgt_id)
            for source, rel, target, src_id, tgt_id in self.relationships
            if (source, rel, target) == (src_label, rel_type, tgt_label)
            and (src_label, src_id) in self.nodes and node(tgt_label, tgt_id)
        }

    def fetch_person_facts(self, node_ids):
        """The same few fields the real client collects for a page."""
        facts = {}
        for node_id in node_ids:
            props = self.nodes.get(("Person", node_id))
            if props is None:
                continue
            department = None
            works = 0
            for (src_label, rel_type, tgt_label, src_id, tgt_id) in self.relationships:
                if src_label != "Person" or src_id != node_id:
                    continue
                if rel_type == "AUTHORED":
                    works += 1
                elif rel_type == "BELONGS_TO" and department is None:
                    named = self.nodes.get((tgt_label, tgt_id), {})
                    department = named.get("name_ru") or named.get("name_en")
            facts[node_id] = {"orcid": props.get("orcid"), "email": props.get("email"),
                              "department": department, "works": works}
        return facts

    def fetch_merged_id_map(self, label):
        """Aliases the way the real client reads them: off the nodes.

        Needed so a publish can re-fold from `merged_ids`.
        """
        return {alias: node_id
                for (node_label, node_id), props in self.nodes.items() if node_label == label
                for alias in props.get("merged_ids") or []}

    def fetch_canonical_id(self, label: str, node_id: str, *, require_unique: bool | None = None) -> str | None:
        """One alias resolved, the way the real client resolves it."""
        if require_unique is None:
            require_unique = label == "Repository"
        matches = [
            key for (kind, key), props in self.nodes.items()
            if kind == label and node_id in (props.get("merged_ids") or ())
        ]
        if require_unique and len(matches) > 1:
            return None
        return next(iter(matches), None)


class FakePanelGraph(FakeGraph):
    """Graph reads for the admin panel and publication workflows."""

    def search_nodes(self, label, fields, searched, query, limit=50, skip=0):
        needle = query.lower()
        found = []
        for (node_label, node_id), props in self.nodes.items():
            if node_label != label:
                continue
            # Matched against `searched`, returned as `fields`: the two
            # differ wherever a listing shows a column the box ignores.
            hit = node_id == query or any(
                needle in str(props.get(name, "")).lower() for name in searched)
            if hit:
                row = {"id": node_id, "exact": node_id == query}
                row.update({name: props.get(name) for name in fields})
                found.append(row)
        found.sort(key=lambda row: (not row["exact"], row["id"]))
        return found[skip:skip + limit]

    def fetch_publications_for_dedup(self, ids):
        return [{"id": work_id, **props} for (label, work_id), props in self.nodes.items()
                if label == "Publication" and work_id in ids]

    def fetch_repository_references(self):
        return [{"id": repo_id, **props} for (label, repo_id), props in self.nodes.items()
                if label == "Repository" and props.get("url")]

    def fetch_version_edges(self, members):
        return {(src, tgt): props.copy()
                for (sl, rel, tl, src, tgt), props in self.relationships.items()
                if (sl, rel, tl) == ("Publication", "IS_VERSION", "Publication")
                and src in members and tgt in members}

    def close(self):
        """The panel closes its client per request; the real one has this."""

    def list_nodes(self, label, fields, limit=50, skip=0, order=None):
        rows = [{"id": node_id, **{name: props.get(name) for name in fields}}
                for (node_label, node_id), props in self.nodes.items() if node_label == label]
        if order:
            # Largest first, missing last, as coalesce(..., -1) does. Zero is
            # a value: `or -1` would level it with what was never collected.
            rows.sort(key=lambda row: (
                -(row[order] if row.get(order) is not None else -1), row["id"]))
        else:
            rows.sort(key=lambda row: row["id"])
        return rows[skip:skip + limit]

    def _by_match(self, label, match_value):
        """The node an edge points at, found the way the loader finds it.

        Edges are stored keyed by whatever addresses the target (a url for a Repository, a login for a
        GitHubProfile) while the real client reports the other end's id, so the fake must return the
        node's id as `other_id`, not the match value.
        """
        for (node_label, node_id), props in self.nodes.items():
            if node_label != label:
                continue
            if node_id == match_value or match_value in props.values():
                return node_id, props
        return match_value, {}

    def fetch_node_relationships(self, label, node_id):
        found = []
        for (src_label, rel_type, tgt_label, src_id, tgt_id), edge_props in self.relationships.items():
            if src_label == label and src_id == node_id:
                other_id, props = self._by_match(tgt_label, tgt_id)
                found.append({"type": rel_type, "labels": [tgt_label], "other_id": other_id,
                              "other_props": props, "props": dict(edge_props), "outgoing": True})
            elif tgt_label == label:
                # Which property the edge is stored against, the way the
                # loader decides it. Comparing against every value of the
                # node instead would attach an edge matched by `url` to a
                # node that merely has the same text in its `name`.
                match_prop = RELATIONSHIPS.get((src_label, rel_type, tgt_label), "id")
                mine = self.nodes.get((label, node_id), {})
                if tgt_id != (node_id if match_prop == "id" else mine.get(match_prop)):
                    continue
                other_props = self.nodes.get((src_label, src_id), {})
                found.append({"type": rel_type, "labels": [src_label], "other_id": src_id,
                              "other_props": other_props, "props": dict(edge_props), "outgoing": False})
        return sorted(found, key=lambda row: (row["type"], row["other_id"]))
