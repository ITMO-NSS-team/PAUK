import json
import unittest
from datetime import datetime, timedelta

from pauk.graph.client import (
    MEMBERSHIP_FIELDS,
    _merge_duplicate_properties,
    _person_membership_update,
    _preserve_merged_person_lists,
)
from pauk.graph.extract import NODE_REGISTRY
from pauk.graph.implementation_code import repository_code_urls
from pauk.graph.implementation_edits import (
    ImplementationChange,
    ImplementationSnapshot,
    implementation_edge_properties,
    updated_implementation_fields,
)
from pauk.graph.mutations import (
    NODE_FIELDS,
    RELATIONSHIPS,
    MutationError,
    NotFound,
    UnknownEntity,
    VersionConflict,
    create_node,
    create_relationship,
    delete_node,
    delete_relationship,
    field_values_equal,
    merge_nodes,
    read_node,
    restore_node,
    snapshot_fields,
    update_node,
    validate_fields,
    validate_relationship,
)


class FieldComparisonTest(unittest.TestCase):
    def test_only_json_formatting_is_ignored(self):
        cases = (
            ("funding", '[{"funder":"Фонд","grant_id":"42"}]',
             '[\n {"grant_id":"42", "funder":"Фонд"}\n]', True),
            ("funding", '[{"amount":true}]', '[{"amount":1}]', False),
            ("funding", '[{"grant_id":"42"}]', '[{"grant_id":"99"}]', False),
            ("funding", '[{"grant_id":"42"},{"grant_id":"99"}]',
             '[{"grant_id":"99"},{"grant_id":"42"}]', False),
            ("title", '["one","two"]', '["one", "two"]', False),
            ("emails", ["a@example.org"], '["a@example.org"]', False),
            ("code_url", "https://example.org/repo", '["https://example.org/repo"]', False),
        )
        for field, before, after, expected in cases:
            with self.subTest(field=field, before=before, after=after):
                self.assertEqual(field_values_equal(field, before, after), expected)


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


class WhitelistTest(unittest.TestCase):
    """The closed sets that keep user input out of interpolated Cypher."""

    def test_every_label_the_loader_publishes_is_editable(self):
        # Compared against the registry itself, not a list written out here: a
        # hand-kept copy would either fail on every new label or, worse, quietly
        # stop covering it.
        published = {spec.labels.split(":")[0] for spec in NODE_REGISTRY.values()}
        self.assertEqual(set(NODE_FIELDS), published)

    def test_the_labels_include_the_ones_the_panel_edits_most(self):
        # A guard against the check above passing on an empty registry.
        self.assertLessEqual({"Person", "Publication", "Repository", "Department"},
                             set(NODE_FIELDS))

    def test_a_person_field_from_either_registry_entry_is_editable(self):
        # Person is in the registry twice, ITMO and external; the two
        # field lists have to be unioned or half of them read as unknown.
        self.assertIn("degree", NODE_FIELDS["Person"])       # itmo_person only
        self.assertIn("orcid", NODE_FIELDS["Person"])        # both

    def test_the_offered_fields_never_include_ones_every_write_refuses(self):
        # created_at is published for Person by the loader but owned by the
        # database; offering it in `admin schema` would advertise an edit
        # that validate_fields then rejects.
        for label, fields in NODE_FIELDS.items():
            with self.subTest(label=label):
                self.assertEqual(fields & {"id", "created_at", "updated_at"}, frozenset())

    def test_an_unknown_label_is_refused(self):
        with self.assertRaises(UnknownEntity):
            validate_fields("Employee", {})

    def test_a_label_carrying_cypher_is_refused(self):
        # Labels are interpolated into the query text, so this is the
        # check standing between an HTTP request and an injection.
        with self.assertRaises(UnknownEntity):
            validate_fields("Person) DETACH DELETE (n", {"name_en": "x"})

    def test_a_field_the_loader_never_publishes_is_refused(self):
        with self.assertRaises(UnknownEntity):
            validate_fields("Person", {"salary": 100})

    def test_fields_the_database_owns_are_refused_by_name(self):
        # These are refused twice over - they are not in the whitelist
        # either - but the reason has to be the accurate one: "the database
        # sets this", not "no such field". Someone who typed `updated_at`
        # should learn it exists and is not theirs to set.
        for field in ("id", "created_at", "updated_at"):
            with self.subTest(field=field), self.assertRaises(UnknownEntity) as caught:
                validate_fields("Person", {field: "anything"})
            self.assertIn("set by the database", str(caught.exception))

    def test_a_known_relationship_returns_the_property_its_target_is_matched_by(self):
        self.assertEqual(validate_relationship("Person", "AUTHORED", "Publication"), "id")
        # Not every target is found by id.
        self.assertEqual(validate_relationship("Repository", "OWNED_BY", "GitHubProfile"), "login")

    def test_a_relationship_the_graph_does_not_have_is_refused(self):
        with self.assertRaises(UnknownEntity):
            validate_relationship("Person", "AUTHORED", "Department")

    def test_every_relationship_in_the_registry_is_offered(self):
        self.assertIn(("Person", "CONTRIBUTED_TO", "Repository"), RELATIONSHIPS)
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository"), RELATIONSHIPS)
        self.assertIn(("Publication", "IS_VERSION", "Publication"), RELATIONSHIPS)


class NodeEditTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")

    def test_reading_a_missing_node_says_so(self):
        with self.assertRaises(NotFound):
            read_node(self.graph, "Person", "nobody")

    def test_creating_a_node_the_pipeline_does_not_know(self):
        created = create_node(self.graph, "Department", "D1", {"name_en": "New lab"})
        self.assertEqual(created["name_en"], "New lab")

    def test_repository_creation_requires_a_nonblank_string_name(self):
        for name_fields in ({}, {"name": None}, {"name": ""}, {"name": " \t\n"}, {"name": 42}):
            with self.subTest(name_fields=name_fields):
                self.graph = FakeGraph()
                with self.assertRaisesRegex(MutationError, "Repository.name"):
                    create_node(self.graph, "Repository", "R1", {
                        "url": "https://github.com/org/repo", **name_fields,
                    })
                self.assertNotIn(("Repository", "R1"), self.graph.nodes)
                self.assertEqual(self.graph.calls, [])

    def test_repository_name_cannot_be_cleared_by_an_ordinary_edit(self):
        self.graph.add("Repository", "R1", name="repo", description="old")
        before = self.graph.fetch_node_properties("Repository", "R1")
        for name in (None, "", " \t\n", 42):
            with self.subTest(name=name):
                with self.assertRaisesRegex(MutationError, "Repository.name"):
                    update_node(self.graph, "Repository", "R1", {"name": name})
                self.assertEqual(self.graph.fetch_node_properties("Repository", "R1"), before)
                self.assertEqual(self.graph.calls, [])

    def test_repository_valid_names_and_unrelated_partial_edits_are_preserved(self):
        created = create_node(self.graph, "Repository", "R1", {
            "name": "Mixed_Case.repo", "url": "https://example.org/repo",
        })
        self.assertEqual(created["name"], "Mixed_Case.repo")
        updated = update_node(self.graph, "Repository", "R1", {"description": None, "stars_num": 0})
        self.assertEqual(updated["name"], "Mixed_Case.repo")
        self.assertIsNone(updated["description"])
        self.assertEqual(updated["stars_num"], 0)
        self.graph.add("Repository", "legacy", description="old")
        updated = update_node(self.graph, "Repository", "legacy", {"description": "new"})
        self.assertNotIn("name", updated)

    def test_repository_snapshot_restore_preserves_historical_empty_names(self):
        for index, fields in enumerate(({}, {"name": None}, {"name": ""}, {"name": " \t"})):
            with self.subTest(fields=fields):
                node_id = f"R{index}"
                restored = restore_node(self.graph, "Repository", node_id, fields)
                self.assertEqual("name" in restored, "name" in fields)
                self.assertEqual(restored.get("name"), fields.get("name"))
                update_node(self.graph, "Repository", node_id, {"name": "repo"})
                restored = update_node(self.graph, "Repository", node_id, {"name": fields.get("name")},
                                       from_snapshot=True)
                self.assertEqual(restored.get("name"), fields.get("name"))

    def test_creating_a_node_that_exists_is_refused(self):
        # Otherwise "create" would quietly become "overwrite".
        with self.assertRaises(MutationError):
            create_node(self.graph, "Person", "A1", {"name_en": "Someone else"})

    def test_a_deleted_publication_can_be_restored_but_not_invented(self):
        with self.assertRaisesRegex(MutationError, "raw -> adapter"):
            create_node(self.graph, "Publication", "W9", {"title": "Paper"})
        restored = restore_node(
            self.graph,
            "Publication",
            "W9",
            {
                "title": "Paper",
                "schema_version": 2,
                "identifiers": [{"scheme": "manual", "value": "work-1"}],
                "source_records": [{
                    "key": "manual:work-1",
                    "source": "manual",
                    "source_id": "work-1",
                }],
                "sources": ["manual"],
                "source_keys": ["manual:work-1"],
                "openalex_url": "",
                "versions": [],
            },
        )
        self.assertEqual(restored["title"], "Paper")
        self.assertEqual(restored["schema_version"], 2)
        self.assertIn("manual:work-1", restored["source_records"])

    def test_publication_snapshot_keeps_read_only_provenance(self):
        snapshot = snapshot_fields("Publication", {
            "id": "pub_source_neutral",
            "updated_at": "2026-11-03T10:00:00",
            "title": "Workshop paper",
            "schema_version": 2,
            "identifiers": '[{"scheme":"manual","value":"work-1"}]',
            "source_records": '[{"key":"manual:work-1"}]',
            "sources": ["manual"],
            "source_keys": ["manual:work-1"],
            "openalex_url": "",
            "versions": "[]",
            "abstract_provenance": "openalex-semantic-v2:content-hash",
        })

        self.assertEqual(snapshot["abstract_provenance"], "openalex-semantic-v2:content-hash")
        self.assertNotIn("id", snapshot)
        self.assertNotIn("updated_at", snapshot)
        self.assertEqual(snapshot["schema_version"], 2)
        self.assertEqual(snapshot["source_keys"], ["manual:work-1"])
        self.assertIn("manual:work-1", snapshot["source_records"])

    def test_semantic_abstract_provenance_is_pipeline_owned(self):
        with self.assertRaises(UnknownEntity):
            validate_fields("Publication", {"abstract_provenance": "fabricated"})

    def test_updating_changes_only_the_fields_given(self):
        updated = update_node(self.graph, "Person", "A1", {"name_ru": "Иванов И. И."})
        self.assertEqual(updated["name_ru"], "Иванов И. И.")
        self.assertEqual(updated["name_en"], "Ivan Petrov")

    def test_an_edit_based_on_a_stale_read_is_refused(self):
        seen = read_node(self.graph, "Person", "A1")["updated_at"]
        update_node(self.graph, "Person", "A1", {"name_ru": "первый"})  # someone else saves
        with self.assertRaises(VersionConflict):
            update_node(self.graph, "Person", "A1", {"name_ru": "второй"}, expected_updated_at=seen)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "первый")

    def test_an_edit_matching_what_was_read_goes_through(self):
        seen = read_node(self.graph, "Person", "A1")["updated_at"]
        update_node(self.graph, "Person", "A1", {"name_ru": "Иванов"}, expected_updated_at=seen)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов")

    def test_deleting_a_lone_node(self):
        self.assertEqual(delete_node(self.graph, "Person", "A1"), 1)
        self.assertNotIn(("Person", "A1"), self.graph.nodes)

    def test_deleting_a_connected_node_needs_cascade(self):
        self.graph.add("Publication", "W1", title="paper")
        create_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "W1")
        with self.assertRaises(MutationError):
            delete_node(self.graph, "Person", "A1")
        self.assertIn(("Person", "A1"), self.graph.nodes)
        self.assertEqual(delete_node(self.graph, "Person", "A1", cascade=True), 1)

    def test_deleting_a_missing_node_says_so(self):
        with self.assertRaises(NotFound):
            delete_node(self.graph, "Person", "nobody")


class RelationshipEditTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.add("Publication", "W1", title="paper")

    def test_linking_two_nodes(self):
        self.assertEqual(
            create_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "W1",
                                {"position": 1}), 1)
        self.assertEqual(
            self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")],
            {"position": 1})

    def test_linking_to_a_node_that_is_not_there(self):
        with self.assertRaises(NotFound):
            create_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "missing")

    def test_unlinking_leaves_both_nodes(self):
        create_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "W1")
        self.assertEqual(
            delete_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "W1"), 1)
        self.assertIn(("Person", "A1"), self.graph.nodes)
        self.assertIn(("Publication", "W1"), self.graph.nodes)

    def test_unlinking_what_was_never_linked_removes_nothing(self):
        self.assertEqual(
            delete_relationship(self.graph, "Person", "AUTHORED", "Publication", "A1", "W1"), 0)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Vitaly Aksenov")
        self.graph.add("Person", "A2", name_en="V. E. Aksenov")

    def test_the_survivor_records_the_id_it_swallowed(self):
        # Without merged_ids the loader recreates the duplicate on the very
        # next publish, and the merge silently undoes itself.
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
        self.assertNotIn(("Person", "A2"), self.graph.nodes)

    def test_merged_ids_is_written_before_the_duplicate_disappears(self):
        # Reversed, a failure between the two steps would leave the
        # duplicate deleted and free to come back unnoticed.
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.assertLess(self.graph.calls.index("upsert_nodes_batch"),
                        self.graph.calls.index("merge_person_nodes_batch"))

    def test_a_second_merge_does_not_duplicate_the_entry(self):
        self.graph.nodes[("Person", "A1")]["merged_ids"] = ["A2"]
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])

    def test_a_label_the_graph_cannot_merge_is_refused(self):
        with self.assertRaises(UnknownEntity):
            merge_nodes(self.graph, "Department", "D1", "D2")

    def test_a_node_cannot_swallow_itself(self):
        with self.assertRaises(MutationError):
            merge_nodes(self.graph, "Person", "A1", "A1")

    def test_merging_something_that_is_not_there(self):
        with self.assertRaises(NotFound):
            merge_nodes(self.graph, "Person", "missing", "A1")


class StoredShapeTest(unittest.TestCase):
    """Neo4j has no nested-map property; the loader keeps four fields as JSON text."""

    def setUp(self):
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")

    def test_snapshot_restoration_keeps_the_field_whitelist_and_version_check(self):
        for patch in ({"id": "other"}, {"updated_at": "old"}, {"unknown": "value"}):
            with self.subTest(patch=patch), self.assertRaises(UnknownEntity):
                update_node(self.graph, "Person", "A1", patch, from_snapshot=True)
            with self.subTest(create=patch), self.assertRaises(UnknownEntity):
                restore_node(self.graph, "Person", "A2", patch)
        seen = self.graph.nodes["Person", "A1"]["updated_at"]
        update_node(self.graph, "Person", "A1", {"name_en": "New name"})
        with self.assertRaises(VersionConflict):
            update_node(self.graph, "Person", "A1", {"emails": False},
                        expected_updated_at=seen, from_snapshot=True)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_en"], "New name")
        self.assertNotIn("emails", self.graph.nodes["Person", "A1"])

    def test_a_nested_field_is_stored_the_way_the_loader_stores_it(self):
        node = update_node(self.graph, "Person", "A1",
                           {"affiliations": [{"name": "ITMO", "years": [2026]}]})
        self.assertIsInstance(node["affiliations"], str)
        self.assertIn("ITMO", node["affiliations"])

    def test_plain_fields_are_left_alone(self):
        node = update_node(self.graph, "Person", "A1", {"name_ru": "Иванов И. И."})
        self.assertEqual(node["name_ru"], "Иванов И. И.")

    def test_a_list_of_plain_values_is_not_json_encoded(self):
        # name_variants is a list too, but the loader stores it as a list:
        # only the four nested-map fields are encoded.
        node = update_node(self.graph, "Person", "A1", {"name_variants": ["I. Petrov"]})
        self.assertEqual(node["name_variants"], ["I. Petrov"])

    def test_creating_a_node_encodes_the_same_fields(self):
        created = create_node(self.graph, "Person", "P9",
                              {"name_raw": "Researcher", "affiliations": [{"name": "ITMO"}]})
        self.assertIsInstance(created["affiliations"], str)

    def test_publication_must_be_created_through_ingestion(self):
        with self.assertRaisesRegex(MutationError, "raw -> adapter"):
            create_node(self.graph, "Publication", "pub_manual", {"title": "paper"})


class SourceProvenanceMergeTest(unittest.TestCase):
    def test_graph_fold_unions_source_provenance_by_stable_key(self):
        canonical = {
            "sources": ["catalog"],
            "source_keys": ["catalog:P1"],
            "identifiers": json.dumps([
                {"scheme": "catalog", "value": "P1", "normalized_key": "catalog:P1"},
            ]),
            "source_records": json.dumps([
                {"source": "catalog", "source_id": "P1", "key": "catalog:P1"},
            ]),
        }
        duplicate = {
            "sources": ["archive"],
            "source_keys": ["archive:A1"],
            "identifiers": json.dumps([
                {"scheme": "archive", "value": "A1", "normalized_key": "archive:A1"},
            ]),
            "source_records": json.dumps([
                {"source": "archive", "source_id": "A1", "key": "archive:A1"},
            ]),
        }
        merged = _merge_duplicate_properties("Publication", canonical, duplicate)
        self.assertEqual(merged["sources"], ["catalog", "archive"])
        self.assertEqual(merged["source_keys"], ["catalog:P1", "archive:A1"])
        self.assertEqual(
            {item["normalized_key"] for item in json.loads(merged["identifiers"])},
            {"catalog:P1", "archive:A1"},
        )
        self.assertEqual(
            {item["key"] for item in json.loads(merged["source_records"])},
            {"catalog:P1", "archive:A1"},
        )


class MergeChainTest(unittest.TestCase):
    """A folded into B, then B into C - A must still resolve to C."""

    def setUp(self):
        self.graph = FakeGraph()

    def test_ids_the_duplicate_had_swallowed_come_along(self):
        self.graph.add("Person", "B", merged_ids=["A"])
        self.graph.add("Person", "C")
        merge_nodes(self.graph, "Person", "B", "C")
        self.assertEqual(sorted(self.graph.nodes[("Person", "C")]["merged_ids"]), ["A", "B"])

    def test_the_canonical_id_never_lands_in_its_own_list(self):
        self.graph.add("Person", "B", merged_ids=["C"])   # stale, points at the survivor
        self.graph.add("Person", "C")
        merge_nodes(self.graph, "Person", "B", "C")
        self.assertNotIn("C", self.graph.nodes[("Person", "C")]["merged_ids"])


if __name__ == "__main__":
    unittest.main()
