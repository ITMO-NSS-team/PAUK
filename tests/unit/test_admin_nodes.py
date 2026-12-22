import json
import re
import unittest
from copy import deepcopy
from unittest.mock import patch
from urllib.parse import quote

import mongomock
from fastapi.testclient import TestClient
from neo4j.time import DateTime
from pymongo.errors import AutoReconnect

from pauk.admin import deps, nodes
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
from pauk.graph import load
from pauk.graph.mutations import NODE_LIST_FIELDS, RELATIONSHIPS, MutationError, merge_nodes
from pauk.graph.overrides import (
    COLLECTION,
    CREATE,
    LINK,
    SET,
    DecisionWriteConflict,
    active_overrides,
    apply_overrides,
    record_override,
    tombstoned_relationships,
)
from pauk.gui.graph_builder.nodes import dense_rank
from pauk.models import GitHubMatchResult, Person
from pauk.pipeline.github_matches import apply_matches, withdraw_matches
from pauk.settings import Settings
from pauk.storage import PreparedStore
from tests.unit.admin_forms import RenderedForms
from tests.unit.test_mutations import FakeGraph


class FakePanelGraph(FakeGraph):
    """FakeGraph plus the two reads the node screens need."""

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


class NodeScreenTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {
            "id": "A1", "name_en": "Ivan Petrov", "name_ru": "Иван Петров",
            "orcid": "0000-0002-1825-0097", "updated_at": "2026-08-01"}
        self.graph.nodes[("Person", "A2")] = {"id": "A2", "name_en": "Anna Petrova"}

        app = build(Settings(), self.db)
        # The route opens an audited client per request; hand it the fake
        # instead, so the screens are exercised without a live Neo4j.
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        token = self.client.cookies[COOKIE]
        return self.db[SESSIONS].find_one({"_id": session_key(token)})["csrf"]

    def test_the_screens_are_closed_without_a_session(self):
        self.assertEqual(self.client.get("/nodes/Person").status_code, 401)
        self.assertEqual(self.client.get("/nodes/Person/A1").status_code, 401)

    def test_an_unknown_label_is_404_and_never_reaches_cypher(self):
        self.sign_in()
        self.assertEqual(self.client.get("/nodes/Malicious").status_code, 404)
        self.assertEqual(self.client.get("/nodes/Person%20MATCH/A1").status_code, 404)

    def test_search_finds_by_name_and_by_id(self):
        self.sign_in()
        by_name = self.client.get("/nodes/Person", params={"q": "petrov"}).text
        self.assertIn("A1", by_name)
        self.assertIn("A2", by_name)
        by_id = self.client.get("/nodes/Person", params={"q": "A1"}).text
        self.assertIn("A1", by_id)

    def test_an_empty_query_lists_what_is_there(self):
        # An empty box means "show me what exists" rather than "find
        # nothing": on an empty graph the difference is between a blank
        # page and seeing that it is in fact empty.
        self.sign_in()
        body = self.client.get("/nodes/Person").text
        self.assertIn("A1", body)
        self.assertIn("A2", body)
        self.assertIn("Показаны 2", body)

    def fill_two_pages(self):
        from pauk.graph.mutations import SEARCH_LIMIT
        for n in range(SEARCH_LIMIT + 10):
            self.graph.nodes[("Repository", f"R{n:03}")] = {"id": f"R{n:03}", "url": f"u{n}"}
        return SEARCH_LIMIT

    def add_repositories(self):
        """Four repositories, numbered against the order they should appear.

        The ids run the other way on purpose: sorted by id this listing
        comes out exactly backwards, so a test that passes here cannot be
        passing because nothing sorts anything.
        """
        self.graph.add("Repository", "R1", url="u1", name="uncollected")
        self.graph.add("Repository", "R2", url="u2", name="popular", stars_num=1200)
        self.graph.add("Repository", "R3", url="u3", name="middling", stars_num=7)
        self.graph.add("Repository", "R4", url="u4", name="quiet", stars_num=0)

    def listed(self, body, label="Repository"):
        """The ids down the listing, in the order it shows them.

        Read off the links rather than by searching the page for an id:
        the same two characters turn up in a CSS class or a token, and a
        test comparing where substrings fall passes or fails on that.
        The "create" button has the shape of a row link and no row behind
        it, so it is dropped rather than counted as the first result.
        """
        return [found for found in re.findall(rf'/nodes/{label}/([^"?]+)"', body)
                if found != "new"]

    def test_the_repository_listing_shows_the_stars(self):
        self.add_repositories()
        self.sign_in()
        body = self.client.get("/nodes/Repository").text
        self.assertIn("stars_num", body)
        self.assertIn("1200", body)

    def test_and_puts_the_popular_ones_first(self):
        # The tab answers "what is popular here". In id order that answer
        # sits wherever the collection happened to put it.
        self.add_repositories()
        self.sign_in()
        self.assertEqual(self.listed(self.client.get("/nodes/Repository").text),
                         ["R2", "R3", "R4", "R1"])

    def test_a_repository_with_no_stars_at_all_comes_after_one_with_zero(self):
        # Cypher sorts null highest, so the never-collected would open the
        # list; treating them as zero puts the pair in id order, backwards here.
        self.add_repositories()
        self.sign_in()
        listed = self.listed(self.client.get("/nodes/Repository").text)
        self.assertLess(listed.index("R4"), listed.index("R1"))

    def test_the_stars_column_is_not_something_the_box_searches(self):
        # A substring match on a number answers "12" with 1200, and the
        # hint under the box would be promising a search nobody wrote.
        self.add_repositories()
        self.sign_in()
        body = self.client.get("/nodes/Repository", params={"q": "12"}).text
        self.assertEqual(self.listed(body), [])
        self.assertNotIn("stars_num)", body)

    def test_but_a_search_still_shows_the_column(self):
        self.add_repositories()
        self.sign_in()
        body = self.client.get("/nodes/Repository", params={"q": "popular"}).text
        self.assertEqual(self.listed(body), ["R2"])
        self.assertIn("1200", body)

    def test_another_label_is_left_in_id_order(self):
        # Only the repositories are read as a ranking.
        self.sign_in()
        body = self.client.get("/nodes/Person").text
        self.assertIn("по возрастанию идентификатора", body)
        self.assertEqual(self.listed(body, "Person"), ["A1", "A2"])

    def test_a_long_listing_offers_the_next_page(self):
        # The listing is capped, so the rest has to be reachable by paging.
        self.fill_two_pages()
        self.sign_in()
        body = self.client.get("/nodes/Repository").text
        self.assertIn("page=2", body)
        self.assertIn("Страница 1", body)

    def test_and_the_next_page_holds_what_the_first_one_cut(self):
        limit = self.fill_two_pages()
        self.sign_in()
        body = self.client.get("/nodes/Repository", params={"page": 2}).text
        self.assertIn(f"R{limit:03}", body)
        self.assertIn("назад", body)

    def test_the_last_page_does_not_offer_another(self):
        self.fill_two_pages()
        self.sign_in()
        self.assertNotIn("page=3", self.client.get("/nodes/Repository", params={"page": 2}).text)

    def test_a_value_with_nowhere_to_break_is_wrapped(self):
        # An address without a single space has nowhere to break: unwrapped,
        # it ran out of its column and over the one beside it.
        long_url = "reijgerigji9ejrgoijergijerigjierjgijergijerignerngoinergnierngijreoi"
        self.graph.add("LinkCandidate", "L1", url=long_url, host="a" * 90)
        self.sign_in()
        body = self.client.get("/nodes/LinkCandidate").text
        self.assertIn(f'class="clip">{long_url}', body)

    def test_a_short_listing_says_nothing_about_pages(self):
        self.sign_in()
        self.assertNotIn("Страница", self.client.get("/nodes/Person").text)

    def test_an_empty_label_says_so_rather_than_showing_a_blank_page(self):
        self.sign_in()
        self.assertIn("пока нет", self.client.get("/nodes/Repository").text)

    def test_a_node_page_shows_its_fields(self):
        self.sign_in()
        body = self.client.get("/nodes/Person/A1").text
        self.assertIn("Ivan Petrov", body)
        self.assertIn("0000-0002-1825-0097", body)

    def test_a_card_opened_from_a_question_offers_the_way_back(self):
        self.sign_in()
        body = self.client.get("/nodes/Person/A1", params={"back": "/review?tab=pressing"}).text
        self.assertIn("к спорному случаю", body)
        self.assertIn('href="/review?tab=pressing"', body)

    def test_a_way_back_off_this_site_is_refused(self):
        # The address comes from the query string, and an unchecked one
        # turns the link into somebody else's.
        self.sign_in()
        body = self.client.get("/nodes/Person/A1",
                               params={"back": "https://evil.example"}).text
        self.assertNotIn("evil.example", body)
        self.assertNotIn("к спорному случаю", body)

    def test_a_missing_node_is_404(self):
        self.sign_in()
        self.assertEqual(self.client.get("/nodes/Person/nope").status_code, 404)

    def test_a_missing_node_answers_with_a_page_and_not_with_json(self):
        # A link out of the review queue must not land on the raw JSON of an
        # unhandled 404, which says nothing to whoever followed it.
        self.sign_in()
        self.assertIn("Этой записи в графе нет", self.client.get("/nodes/Person/nope").text)

    def test_an_id_folded_away_opens_the_record_that_swallowed_it(self):
        # The question names the id as it stood when asked; the fold came
        # later and left it only in the survivor's merged_ids.
        self.graph.nodes[("Person", "A1")]["merged_ids"] = ["A9"]
        self.sign_in()
        response = self.client.get("/nodes/Person/A9")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/nodes/Person/A1?folded=A9")

    def test_and_that_record_says_which_id_led_there(self):
        self.graph.nodes[("Person", "A1")]["merged_ids"] = ["A9"]
        self.sign_in()
        body = self.client.get("/nodes/Person/A1", params={"folded": "A9"}).text
        self.assertIn("склеили с этой", body)
        self.assertIn('class="val">A9</span>', body)

    def test_a_fold_the_record_does_not_carry_is_not_repeated_back(self):
        # The id comes in from the address bar. A page that printed
        # whatever it was handed would state a fold that never happened.
        self.sign_in()
        self.assertNotIn("свели с этой",
                         self.client.get("/nodes/Person/A1", params={"folded": "A9"}).text)

    def test_an_edit_reaches_the_graph_and_is_recorded_as_a_decision(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/A1",
                                    data={"csrf": csrf, "name_ru": "Пётр Иванов", "note": "по письму"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Пётр Иванов")
        (override,) = active_overrides(self.db)
        self.assertEqual(override["fields"], {"name_ru": "Пётр Иванов"})
        self.assertEqual(override["actor"], "user:roman")
        self.assertEqual(override["note"], "по письму")
        # What the pipeline had is kept, so the conflict screen can later
        # say what the source now claims.
        self.assertEqual(override["auto_value"], {"name_ru": "Иван Петров"})

    def test_submitting_the_form_unchanged_records_nothing(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/A1", data={"csrf": csrf, "name_en": "Ivan Petrov"})
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_only_the_changed_field_is_written(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/A1",
                         data={"csrf": csrf, "name_en": "Ivan Petrov", "name_ru": "Пётр Иванов"})
        (override,) = active_overrides(self.db)
        self.assertEqual(set(override["fields"]), {"name_ru"})

    def test_clearing_a_box_stores_nothing_rather_than_an_empty_string(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/A1", data={"csrf": csrf, "orcid": ""})
        self.assertIsNone(self.graph.nodes[("Person", "A1")]["orcid"])

    def test_a_field_outside_the_whitelist_is_dropped_and_the_rest_still_saves(self):
        # The route filters by the whitelist before the mutation layer sees
        # the patch. Without that filter the extra field would reach
        # validate_fields, be refused, and take the legitimate edit down
        # with it - so asserting the junk is absent is not enough on its
        # own; the real edit has to have gone through.
        csrf = self.sign_in()
        response = self.client.post(
            "/nodes/Person/A1",
            data={"csrf": csrf, "name_ru": "Пётр", "is_admin": "yes", "id": "hacked"})
        self.assertEqual(response.status_code, 303)
        node = self.graph.nodes[("Person", "A1")]
        self.assertEqual(node["name_ru"], "Пётр")
        self.assertNotIn("is_admin", node)
        self.assertEqual(node["id"], "A1")

    def test_an_edit_without_the_csrf_token_is_refused(self):
        self.sign_in()
        response = self.client.post("/nodes/Person/A1", data={"name_ru": "Взлом"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иван Петров")

    def test_an_edit_with_a_forged_csrf_token_is_refused(self):
        self.sign_in()
        response = self.client.post("/nodes/Person/A1", data={"csrf": "forged", "name_ru": "Взлом"})
        self.assertEqual(response.status_code, 403)

    def test_a_viewer_cannot_edit(self):
        csrf = self.sign_in(login="guest")
        response = self.client.post("/nodes/Person/A1", data={"csrf": csrf, "name_ru": "Правка"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иван Петров")

    def test_a_viewer_can_still_read(self):
        self.sign_in(login="guest")
        self.assertEqual(self.client.get("/nodes/Person/A1").status_code, 200)

    def test_deleting_removes_the_node_and_leaves_a_tombstone(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/delete/A2", data={"csrf": csrf})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)
        (override,) = active_overrides(self.db)
        self.assertEqual(override["op"], "delete")

    def test_a_refused_delete_leaves_no_tombstone_behind(self):
        # A node with relationships is refused without cascade; a tombstone
        # recorded anyway would delete it on the next publish.
        csrf = self.sign_in()
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        response = self.client.post("/nodes/Person/delete/A1", data={"csrf": csrf})
        self.assertEqual(response.status_code, 400)
        self.assertIn(("Person", "A1"), self.graph.nodes)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)


if __name__ == "__main__":
    unittest.main()


class RelationshipScreenTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1", "name_en": "Ivan Petrov"}
        self.graph.nodes[("Publication", "W1")] = {"id": "W1", "title": "A paper"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        return self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def link_data(self, csrf, **extra):
        return {"csrf": csrf, "triple": "Person|AUTHORED|Publication",
                "other_id": "W1", **extra}

    def test_a_link_is_created_between_two_nodes(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/rel/add/A1", data=self.link_data(csrf))
        self.assertEqual(response.status_code, 303)
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W1"), self.graph.relationships)

    def test_manual_implementation_edits_reconcile_publication_fields_from_either_card(self) -> None:
        url = "https://github.com/org/tool"
        self.graph.add("Repository", "R1", url=url)
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        paper = self.graph.nodes["Publication", "W1"]
        form = self.link_data(self.sign_in(), triple="|".join(edge[:3]), other_id="R1")
        result = self.client.post("/nodes/Publication/rel/add/W1", data=form)
        self.assertEqual(result.status_code, 303)
        self.assertIn(edge, self.graph.relationships)
        self.assertTrue(paper["has_code"])
        self.assertEqual(json.loads(paper["code_url"]), [url])
        paper.update(has_code=False, code_url=None)
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 1)
        self.assertTrue(paper["has_code"])
        self.assertEqual(json.loads(paper["code_url"]), [url])
        form.update(other_id="W1", note="Correction")
        result = self.client.post("/nodes/Repository/rel/delete/R1", data=form)
        self.assertEqual(result.status_code, 303)
        self.assertNotIn(edge, self.graph.relationships)
        self.assertFalse(paper["has_code"])
        self.assertNotIn("code_url", paper)
        self.assertEqual(self.db[COLLECTION].find_one({"op": "delete"})["note"], "Correction")
        paper.update(has_code=True, code_url=url)
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 1)
        self.assertFalse(paper["has_code"])
        self.assertNotIn("code_url", paper)

    def test_failed_implementation_delete_restores_fields_and_edge(self) -> None:
        url = "https://github.com/org/tool"
        self.graph.add("Repository", "R1", url=url)
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        self.graph.relationships[edge] = {"source": "import"}
        paper = self.graph.nodes["Publication", "W1"]
        paper.update(has_code=True, code_url=url)
        form = self.link_data(self.sign_in(), triple="|".join(edge[:3]))
        with patch("pauk.graph.overrides.record_relationship_override", side_effect=AutoReconnect("offline")):
            response = self.client.post("/nodes/Repository/rel/delete/R1", data=form)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.graph.relationships[edge], {"source": "import"})
        self.assertTrue(paper["has_code"])
        self.assertEqual(paper["code_url"], url)

    def test_a_created_link_is_claimed_as_somebody_decision(self):
        # Nothing ever reapplies it - publishing leaves an edge it has no
        # row for alone. It is written down so a prune can tell it from an
        # edge the pipeline made and has since stopped making.
        csrf = self.sign_in()
        self.client.post("/nodes/Person/rel/add/A1", data=self.link_data(csrf))
        (claim,) = list(self.db[COLLECTION].find())
        self.assertEqual((claim["kind"], claim["op"], claim["active"]),
                         ("rel", LINK, True))

    def test_a_relationship_outside_the_eleven_known_triples_is_refused(self):
        # A malformed triple is a 400 - the form cannot produce one, so it
        # means the request was hand-made. An unknown but well-formed triple
        # is refused by the mutation layer and comes back on the page.
        csrf = self.sign_in()
        for triple in ("nonsense", "Person|AUTHORED"):
            response = self.client.post(
                "/nodes/Person/rel/add/A1",
                data={"csrf": csrf, "triple": triple, "other_id": "W1"})
            self.assertEqual(response.status_code, 400, triple)
        for triple in ("Person|OWNS|Publication", "Person|AUTHORED|Malicious"):
            response = self.client.post(
                "/nodes/Person/rel/add/A1",
                data={"csrf": csrf, "triple": triple, "other_id": "W1"})
            self.assertEqual(response.status_code, 303, triple)
            self.assertIn("error=", response.headers["location"], triple)
        self.assertEqual(self.graph.relationships, {})

    def test_an_empty_other_end_is_refused(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/rel/add/A1",
                                    data=self.link_data(csrf, other_id="  "))
        self.assertEqual(response.status_code, 400)

    def test_linking_to_a_node_that_does_not_exist_returns_with_a_reason(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/rel/add/A1",
                                    data=self.link_data(csrf, other_id="W-missing"))
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertEqual(self.graph.relationships, {})

    def test_unlinking_removes_the_edge_and_tombstones_it(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/rel/add/A1", data=self.link_data(csrf))
        response = self.client.post("/nodes/Person/rel/delete/A1", data=self.link_data(csrf))
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"), self.graph.relationships)
        # Here the decision does matter: MERGE would rebuild this edge.
        (override,) = active_overrides(self.db)
        self.assertEqual(override["kind"], "rel")
        self.assertEqual(override["rel_type"], "AUTHORED")
        self.assertEqual(override["actor"], "user:roman")

    def test_unlinking_something_that_is_not_linked_is_404_and_records_nothing(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/rel/delete/A1", data=self.link_data(csrf))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_the_node_page_offers_only_the_links_its_label_allows(self):
        self.sign_in()
        body = self.client.get("/nodes/Person/A1").text
        self.assertIn("Person|AUTHORED|Publication", body)
        self.assertNotIn("Publication|MENTIONS_LINK|Repository", body)

    def test_a_viewer_can_neither_link_nor_unlink(self):
        csrf = self.sign_in(login="guest")
        for path in ("/nodes/Person/rel/add/A1", "/nodes/Person/rel/delete/A1"):
            self.assertEqual(self.client.post(path, data=self.link_data(csrf)).status_code, 403)
        self.assertEqual(self.graph.relationships, {})

    def test_linking_without_the_csrf_token_is_refused(self):
        self.sign_in()
        response = self.client.post("/nodes/Person/rel/add/A1",
                                    data={"triple": "Person|AUTHORED|Publication", "other_id": "W1"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.graph.relationships, {})

    def test_the_page_node_is_placed_on_whichever_end_matches_its_label(self):
        # Opened from the publication's side, the person is the one typed
        # in and the publication is still the target.
        csrf = self.sign_in()
        self.client.post("/nodes/Publication/rel/add/W1",
                         data={"csrf": csrf, "triple": "Person|AUTHORED|Publication",
                               "other_id": "A1"})
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W1"), self.graph.relationships)


class RelationshipDirectionTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Department", "D1", name_en="Child")
        self.graph.add("Department", "D2", name_en="Parent")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.forward = ("Department", "PART_OF", "Department", "D1", "D2")
        self.reverse = ("Department", "PART_OF", "Department", "D2", "D1")

    def link_form(self, node_id, words, other_id):
        body = self.client.get(f"/nodes/Department/{node_id}").text
        form = RenderedForms(body).with_button("Связать")
        option = next(option for option in form["selects"]["triple"]
                      if option["text"].strip().startswith(words))
        form["fields"].update(triple=option["value"], other_id=other_id)
        return form

    def unlink_form(self, words):
        body = self.client.get("/nodes/Department/D2").text
        row = next(block.split("</tr>", 1)[0] for block in body.split("<tr>")
                   if f"<b>{words}</b>" in block)
        return RenderedForms(row).with_button("отвязать")

    def test_incoming_and_outgoing_department_options_have_distinct_values(self):
        incoming = self.link_form("D2", "включает подразделение", "D1")
        outgoing = self.link_form("D2", "входит в подразделение", "D1")

        self.assertNotEqual(incoming["fields"]["triple"], outgoing["fields"]["triple"])

    def test_linking_from_the_parent_card_places_the_child_at_the_source(self):
        form = self.link_form("D2", "включает подразделение", "D1")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertIn(self.forward, self.graph.relationships)
        self.assertNotIn(self.reverse, self.graph.relationships)
        (claim,) = active_overrides(self.db)
        self.assertEqual((claim["src_id"], claim["target_id"]), ("D1", "D2"))

    def test_linking_from_the_child_card_places_the_parent_at_the_target(self):
        form = self.link_form("D1", "входит в подразделение", "D2")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertIn(self.forward, self.graph.relationships)
        self.assertNotIn(self.reverse, self.graph.relationships)

    def test_unlinking_an_incoming_edge_preserves_the_outgoing_edge(self):
        self.graph.relationships.update({self.forward: {}, self.reverse: {}})
        form = self.unlink_form("включает подразделение")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertNotIn(self.forward, self.graph.relationships)
        self.assertIn(self.reverse, self.graph.relationships)
        (decision,) = active_overrides(self.db)
        self.assertEqual((decision["src_id"], decision["target_id"]), ("D1", "D2"))

    def test_unlinking_an_outgoing_edge_preserves_the_incoming_edge(self):
        self.graph.relationships.update({self.forward: {}, self.reverse: {}})
        form = self.unlink_form("входит в подразделение")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertNotIn(self.reverse, self.graph.relationships)
        self.assertIn(self.forward, self.graph.relationships)

    def test_a_legacy_ambiguous_form_is_refused_without_changing_the_graph(self):
        self.graph.relationships.update({self.forward: {}, self.reverse: {}})
        form = self.link_form("D2", "включает подразделение", "D1")
        form["fields"]["triple"] = "Department|PART_OF|Department"
        for action in ("add", "delete"):
            with self.subTest(action=action):
                response = self.client.post(f"/nodes/Department/rel/{action}/D2", data=form["fields"])

                self.assertEqual(response.status_code, 400)
                self.assertIn("заново", response.json()["detail"])
                self.assertEqual(set(self.graph.relationships), {self.forward, self.reverse})
                self.assertEqual(active_overrides(self.db), [])

    def test_a_direction_that_does_not_belong_to_the_card_is_refused(self):
        form = self.link_form("D2", "включает подразделение", "D1")
        for triple in ("outgoing|Person|AUTHORED|Publication",
                       "incoming|Department|PART_OF|Organization"):
            with self.subTest(triple=triple):
                response = self.client.post(form["action"], data={**form["fields"], "triple": triple})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.graph.relationships, {})


class CreateNodeTest(unittest.TestCase):
    """Adding a node the pipeline does not know about."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1", "name_en": "Ivan Petrov"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        return self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_the_form_is_not_mistaken_for_a_node_called_new(self):
        # /nodes/Person/new must reach the form, not a lookup for a node
        # whose id happens to be "new".
        self.sign_in()
        response = self.client.get("/nodes/Person/new")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Новый Person", response.text)

    def test_a_node_is_created_and_the_page_opens_on_it(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/new",
                                    data={"csrf": csrf, "id": "A9", "name_en": "New Person"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/nodes/Person/A9?created=1")
        self.assertEqual(self.graph.nodes[("Person", "A9")]["name_en"], "New Person")

    def test_a_hand_made_node_is_claimed_as_somebody_decision(self):
        # The loader only touches ids it has rows for, so nothing has to
        # reapply this. It is written down because no row will ever explain
        # the record, and a prune would take it for a leftover.
        csrf = self.sign_in()
        self.client.post("/nodes/Person/new", data={"csrf": csrf, "id": "A9",
                                                    "name_ru": "Новый"})
        (claim,) = list(self.db[COLLECTION].find())
        self.assertEqual((claim["op"], claim["target_id"], claim["active"]),
                         (CREATE, "A9", True))
        self.assertEqual(claim["fields"], {"name_ru": "Новый"})

    def test_a_node_without_an_id_is_refused(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/new", data={"csrf": csrf, "id": "  "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.graph.nodes), 1)

    def test_an_id_that_is_taken_is_refused_rather_than_overwriting(self):
        csrf = self.sign_in()
        response = self.client.post("/nodes/Person/new",
                                    data={"csrf": csrf, "id": "A1", "name_en": "Impostor"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_en"], "Ivan Petrov")

    def test_empty_boxes_are_left_out_rather_than_stored_as_nothing(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/new",
                         data={"csrf": csrf, "id": "A9", "name_en": "New", "orcid": ""})
        self.assertNotIn("orcid", self.graph.nodes[("Person", "A9")])

    def test_a_field_outside_the_whitelist_is_dropped(self):
        csrf = self.sign_in()
        self.client.post("/nodes/Person/new",
                         data={"csrf": csrf, "id": "A9", "name_en": "New", "is_admin": "yes"})
        self.assertNotIn("is_admin", self.graph.nodes[("Person", "A9")])

    def test_an_unknown_label_never_reaches_the_graph(self):
        csrf = self.sign_in()
        self.graph.calls.clear()
        response = self.client.post("/nodes/Malicious/new", data={"csrf": csrf, "id": "X"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.graph.calls, [])

    def test_creating_without_the_csrf_token_is_refused(self):
        self.sign_in()
        response = self.client.post("/nodes/Person/new", data={"id": "A9"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(("Person", "A9"), self.graph.nodes)

    def test_a_viewer_sees_no_way_in_and_is_refused_at_the_door(self):
        csrf = self.sign_in(login="guest")
        self.assertNotIn("/nodes/Person/new", self.client.get("/nodes/Person").text)
        self.assertEqual(self.client.get("/nodes/Person/new").status_code, 403)
        self.assertEqual(
            self.client.post("/nodes/Person/new", data={"csrf": csrf, "id": "A9"}).status_code, 403)

    def test_an_editor_is_offered_the_button(self):
        self.sign_in()
        self.assertIn("/nodes/Person/new", self.client.get("/nodes/Person").text)


class DeleteConfirmationTest(unittest.TestCase):
    """Deleting is irreversible, so the page asks before submitting."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1", "name_en": "Ivan Petrov"}
        self.graph.nodes[("Publication", "W1")] = {"id": "W1", "title": "A paper"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        return self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_the_page_asks_before_deleting(self):
        self.sign_in()
        body = self.client.get("/nodes/Person/A1").text
        self.assertIn("confirm(", body)
        self.assertIn("Удалить Person A1?", body)
        self.assertIn("необратимо", body)

    def test_the_warning_counts_the_links_that_go_with_it(self):
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        self.sign_in()
        body = self.client.get("/nodes/Person/A1").text
        self.assertIn("1 связь", body)

    def test_a_viewer_is_shown_no_delete_form_at_all(self):
        self.sign_in(login="guest")
        body = self.client.get("/nodes/Person/A1").text
        self.assertNotIn("delete-form", body)
        self.assertNotIn("confirm(", body)

    def test_the_confirmation_is_not_the_only_thing_standing_in_the_way(self):
        # A prompt lives in the browser and can be skipped by posting
        # directly, so the server checks still have to hold on their own.
        self.sign_in(login="guest")
        csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]
        response = self.client.post("/nodes/Person/delete/A1", data={"csrf": csrf})
        self.assertEqual(response.status_code, 403)
        self.assertIn(("Person", "A1"), self.graph.nodes)


class LinkMistakeTest(unittest.TestCase):
    """What the panel says when the other end cannot be found."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1"}
        self.graph.nodes[("Publication", "W1")] = {"id": "W1"}
        self.graph.nodes[("Repository", "R1")] = {
            "id": "R1", "url": "https://github.com/itmo/pauk"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def link(self, page, triple, other):
        label, node_id = page.split("/", 1)
        return self.client.post(f"/nodes/{label}/rel/add/{node_id}",
                                data={"csrf": self.csrf, "triple": triple, "other_id": other})

    def reason(self, response):
        from urllib.parse import unquote
        location = response.headers.get("location", "")
        return unquote(location.split("error=")[1]) if "error=" in location else ""

    def test_a_missing_other_end_returns_to_the_form_not_a_json_error(self):
        # A typo is an ordinary mistake: the person needs the form back,
        # with the reason, rather than a bare 400 page.
        response = self.link("Person/A1", "Person|AUTHORED|Publication", "W-999")
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/nodes/Person/A1?error="))
        self.assertIn("W-999", self.reason(response))

    def test_an_id_pasted_where_a_url_is_wanted_says_which_field_to_use(self):
        # Two of the eleven links match on something other than an id, and
        # this is the mistake people make.
        response = self.link("Publication/W1", "Publication|MENTIONS_LINK|Repository", "R1")
        reason = self.reason(response)
        self.assertIn("url", reason)
        self.assertIn("адрес репозитория", reason)

    def test_an_id_pasted_where_a_login_is_wanted_says_so_too(self):
        response = self.link("Repository/R1", "Repository|OWNED_BY|GitHubProfile", "12345")
        reason = self.reason(response)
        self.assertIn("login", reason)
        self.assertIn("логин", reason)

    def test_the_right_value_still_links(self):
        response = self.link("Publication/W1", "Publication|MENTIONS_LINK|Repository",
                             "https://github.com/itmo/pauk")
        self.assertEqual(response.headers["location"], "/nodes/Publication/W1?linked=1")

    def test_the_reason_is_shown_on_the_page(self):
        body = self.client.get("/nodes/Person/A1", params={"error": "нет такого узла"}).text
        self.assertIn("нет такого узла", body)

    def test_the_form_says_what_to_type_before_the_mistake_happens(self):
        body = self.client.get("/nodes/Repository/R1").text
        self.assertIn("по login", body)


class LinkDirectionTest(unittest.TestCase):
    """Which side the open node is on, and how the other one is addressed."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Repository", "R1")] = {
            "id": "R1", "url": "https://github.com/itmo/pauk"}
        self.graph.nodes[("Publication", "W1")] = {"id": "W1"}
        self.graph.nodes[("GitHubProfile", "G1")] = {"id": "G1", "login": "octocat"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def link(self, page, triple, other):
        label, node_id = page.split("/", 1)
        return self.client.post(f"/nodes/{label}/rel/add/{node_id}",
                                data={"csrf": self.csrf, "triple": triple, "other_id": other})

    def test_an_incoming_link_works_when_this_node_is_matched_by_a_url(self):
        # The link matches its target by url, and here the target is the
        # open repository - sending its id found nothing at all.
        response = self.link("Repository/R1", "Publication|MENTIONS_LINK|Repository", "W1")
        self.assertEqual(response.headers["location"], "/nodes/Repository/R1?linked=1")
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1",
                       "https://github.com/itmo/pauk"), self.graph.relationships)

    def test_an_incoming_link_works_when_this_node_is_matched_by_a_login(self):
        response = self.link("GitHubProfile/G1", "Repository|OWNED_BY|GitHubProfile", "R1")
        self.assertEqual(response.headers["location"], "/nodes/GitHubProfile/G1?linked=1")
        self.assertIn(("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat"),
                      self.graph.relationships)

    def test_the_form_asks_for_an_id_when_the_other_end_is_the_source(self):
        # match_prop describes the target. On an incoming link the target is
        # this node, so telling the person to type a url would be wrong.
        body = self.client.get("/nodes/Repository/R1").text
        self.assertIn("упомянут в публикации – указать Publication по id", body)
        self.assertIn("принадлежит аккаунту – указать GitHubProfile по login", body)

    def test_a_node_missing_the_field_the_link_matches_on_says_so(self):
        self.graph.nodes[("Repository", "R2")] = {"id": "R2"}      # no url
        response = self.link("Repository/R2", "Publication|MENTIONS_LINK|Repository", "W1")
        from urllib.parse import unquote
        reason = unquote(response.headers["location"].split("error=")[1])
        self.assertIn("не заполнено поле url", reason)

    def test_links_are_shown_in_words_not_only_as_edge_types(self):
        self.graph.relationships[("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat")] = {}
        body = self.client.get("/nodes/Repository/R1").text
        self.assertIn("принадлежит аккаунту", body)
        self.assertIn("OWNED_BY", body)          # the type stays for checking against the schema

    def test_the_phrase_is_read_from_the_side_you_are_looking_from(self):
        self.graph.relationships[("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat")] = {}
        self.assertIn("принадлежит аккаунту", self.client.get("/nodes/Repository/R1").text)
        self.assertIn("владеет репозиторием", self.client.get("/nodes/GitHubProfile/G1").text)


class ConcurrentEditTest(unittest.TestCase):
    """Two people editing one record must not overwrite each other."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        for who in ("roman", "petrov"):
            create_user(self.db, who, "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иван")

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.app = app

    def open_form(self, login):
        """Sign in and read the page, as a person would before editing."""
        client = TestClient(self.app, follow_redirects=False)
        client.post("/login", data={"login": login, "password": "hunter2"})
        page = client.get("/nodes/Person/A1").text
        return client, RenderedForms(page).with_button("Сохранить")["fields"]

    def delayed_decision(self, first_changes, second_changes, after_second=None):
        first, form = self.open_form("roman")
        original = nodes.record_override
        interleaved = False

        def save_second_before_recording_first(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                second, fresh = self.open_form("petrov")
                response = second.post("/nodes/Person/A1", data={**fresh, **second_changes})
                self.assertIn("saved=1", response.headers["location"])
                if after_second is not None:
                    after_second(second)
            return original(*args, **kwargs)

        with patch.object(nodes, "record_override", save_second_before_recording_first):
            response = first.post("/nodes/Person/A1", data={**form, **first_changes})
        self.assertTrue(interleaved)
        return response

    def test_delayed_decision_preserves_the_latest_field_after_reapply(self):
        response = self.delayed_decision(
            {"name_ru": "Пётр", "note": "first"}, {"name_ru": "Иоанн", "note": "second"})

        self.assertEqual(response.status_code, 303)
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["fields"]["name_ru"], "Иоанн")
        self.assertEqual(decision["actor"], "user:petrov")
        self.assertEqual(decision["note"], "second")
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иоанн")

    def test_delayed_decision_preserves_independent_fields(self):
        response = self.delayed_decision({"name_ru": "Пётр"}, {"email": "new@example.org"})

        self.assertEqual(response.status_code, 303)
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["fields"], {"name_ru": "Пётр", "email": "new@example.org"})
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Пётр")
        self.assertEqual(self.graph.nodes["Person", "A1"]["email"], "new@example.org")

    def test_delayed_decision_keeps_the_original_value_for_undo(self):
        self.delayed_decision({"name_ru": "Пётр"}, {"name_ru": "Иоанн"})
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["auto_value"]["name_ru"], "Иван")
        client, _ = self.open_form("roman")
        form = RenderedForms(client.get("/overrides").text).with_button("отменить")

        response = client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иван")
        self.assertEqual(active_overrides(self.db), [])

    def test_a_delayed_decision_cannot_reactivate_an_undone_edit(self):
        def undo(second):
            form = RenderedForms(second.get("/overrides").text).with_button("отменить")
            self.assertEqual(second.post(form["action"], data=form["fields"]).status_code, 303)

        response = self.delayed_decision({"name_ru": "Пётр"}, {"name_ru": "Иоанн"}, undo)

        self.assertIn(response.status_code, (409, 503))
        self.assertEqual(active_overrides(self.db), [])
        before = dict(self.graph.nodes["Person", "A1"])
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Person", "A1"], before)

    def test_a_delayed_decision_cannot_replace_a_deletion(self):
        def delete(second):
            form = RenderedForms(second.get("/nodes/Person/A1").text).with_button("Удалить")
            self.assertEqual(second.post(form["action"], data=form["fields"]).status_code, 303)

        response = self.delayed_decision({"name_ru": "Пётр"}, {"name_ru": "Иоанн"}, delete)

        self.assertIn(response.status_code, (409, 503))
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["op"], "delete")
        self.assertNotIn(("Person", "A1"), self.graph.nodes)

    def test_a_new_edit_after_undo_does_not_reapply_the_cancelled_field(self):
        first, form = self.open_form("roman")
        first.post("/nodes/Person/A1", data={**form, "name_ru": "Пётр"})
        undo = RenderedForms(first.get("/overrides").text).with_button("отменить")
        self.assertEqual(first.post(undo["action"], data=undo["fields"]).status_code, 303)
        second, fresh = self.open_form("petrov")

        response = second.post("/nodes/Person/A1", data={**fresh, "email": "new@example.org"})

        self.assertEqual(response.status_code, 303)
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["fields"], {"email": "new@example.org"})
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иван")

    def test_another_save_between_the_read_and_write_is_detected(self):
        first, form_first = self.open_form("roman")
        second, form_second = self.open_form("petrov")
        interleaved = False

        def save_other_first(original):
            def call(*args, **kwargs):
                nonlocal interleaved
                if not interleaved:
                    interleaved = True
                    response = second.post("/nodes/Person/A1",
                                           data={**form_second, "name_ru": "Иоанн"})
                    self.assertIn("saved=1", response.headers["location"])
                return original(*args, **kwargs)
            return call

        with patch.object(self.graph, "upsert_nodes_batch",
                          save_other_first(self.graph.upsert_nodes_batch)), \
                patch.object(self.graph, "update_node_properties", save_other_first(
                    getattr(self.graph, "update_node_properties", None)), create=True):
            response = first.post("/nodes/Person/A1", data={**form_first, "name_ru": "Пётр"})

        self.assertTrue(interleaved)
        self.assertIn("stale=1", response.headers["location"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иоанн")
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["fields"]["name_ru"], "Иоанн")

    def test_a_node_deleted_between_read_and_write_is_not_recreated(self):
        client, form = self.open_form("roman")

        def delete_before_update(original):
            def call(*args, **kwargs):
                self.graph.nodes.pop(("Person", "A1"), None)
                return original(*args, **kwargs)
            return call

        with patch.object(self.graph, "upsert_nodes_batch",
                          delete_before_update(self.graph.upsert_nodes_batch)), \
                patch.object(self.graph, "update_node_properties", delete_before_update(
                    getattr(self.graph, "update_node_properties", None)), create=True):
            response = client.post("/nodes/Person/A1", data={**form, "name_ru": "Пётр"})

        self.assertEqual(response.status_code, 303)
        self.assertNotIn("saved=1", response.headers["location"])
        self.assertNotIn(("Person", "A1"), self.graph.nodes)
        self.assertEqual(active_overrides(self.db), [])

    def test_failed_recording_cannot_roll_back_a_later_successful_edit(self):
        first, form_first = self.open_form("roman")
        original = nodes.record_override
        interleaved = False

        def save_other_then_fail(*args, **kwargs):
            nonlocal interleaved
            if interleaved:
                return original(*args, **kwargs)
            interleaved = True
            second, fresh_form = self.open_form("petrov")
            response = second.post("/nodes/Person/A1", data={**fresh_form, "name_ru": "Иоанн"})
            self.assertIn("saved=1", response.headers["location"])
            raise AutoReconnect("first decision was not written")

        with patch.object(nodes, "record_override", save_other_then_fail):
            response = first.post("/nodes/Person/A1", data={**form_first, "name_ru": "Пётр"})

        self.assertEqual(response.status_code, 503)
        self.assertIn("не откатилась", response.json()["detail"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иоанн")
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["fields"]["name_ru"], "Иоанн")

    def test_the_second_save_is_refused_rather_than_silently_winning(self):
        # Both open the same record; the first saves, then the second.
        # Without this the second write simply replaced the first and
        # nobody was told.
        first, form_first = self.open_form("roman")
        second, form_second = self.open_form("petrov")

        first.post("/nodes/Person/A1", data={**form_first, "name_ru": "Пётр"})
        response = second.post("/nodes/Person/A1", data={**form_second, "name_ru": "Иоанн"})

        self.assertIn("stale=1", response.headers["location"])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Пётр")

    def test_the_refusal_is_explained_on_the_page(self):
        client, _ = self.open_form("roman")
        body = client.get("/nodes/Person/A1", params={"stale": "1"}).text
        self.assertIn("изменил кто-то ещё", body)

    def test_reopening_the_page_lets_the_edit_go_through(self):
        first, form_first = self.open_form("roman")
        second, form_second = self.open_form("petrov")
        first.post("/nodes/Person/A1", data={**form_first, "name_ru": "Пётр"})
        second.post("/nodes/Person/A1", data={**form_second, "name_ru": "Иоанн"})

        # Reading the page again picks up the new updated_at. The client
        # has to be the one that read it: the csrf token belongs to that
        # session, not to the earlier one.
        again, fresh = self.open_form("petrov")
        response = again.post("/nodes/Person/A1", data={**fresh, "name_ru": "Иоанн"})
        self.assertIn("saved=1", response.headers["location"])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иоанн")

    def test_the_form_carries_the_moment_it_was_rendered(self):
        _, form = self.open_form("roman")
        self.assertEqual(form["seen_at"], str(self.graph.nodes[("Person", "A1")]["updated_at"]))

    def test_an_edit_still_works_when_nobody_else_touched_the_record(self):
        client, form = self.open_form("roman")
        response = client.post("/nodes/Person/A1", data={**form, "name_ru": "Пётр"})
        self.assertIn("saved=1", response.headers["location"])


class UnlinkByMatchFieldTest(unittest.TestCase):
    """Removing an edge addressed by something other than an id.

    Two of the eleven relationships are matched that way - a Repository by
    url, a GitHubProfile by login. Sending the other end's id finds no edge
    at all, and the panel answered "there is no such link" for a link that
    plainly existed.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Repository", "R1", url="https://github.com/itmo/pauk", name="pauk")
        self.graph.add("Publication", "W1", title="A paper")
        self.graph.add("GitHubProfile", "G1", login="octocat")
        self.graph.relationships[
            ("Publication", "MENTIONS_LINK", "Repository", "W1",
             "https://github.com/itmo/pauk")] = {}
        self.graph.relationships[
            ("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat")] = {}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def form_value(self, page, triple):
        """What the page would submit to unlink one particular edge.

        Picked by triple rather than by position: a record can have several
        links, and the first form on the page is not necessarily the one
        under test.
        """
        body = self.client.get(page).text
        for form in RenderedForms(body).forms:
            if "/rel/delete/" in form["action"] and form["fields"].get("triple", "").split("|", 1)[-1] == triple:
                return form["fields"]["other_id"]
        raise AssertionError(f"на странице нет формы отвязки для {triple}")

    def test_the_page_offers_the_value_the_edge_is_matched_by(self):
        # From the publication's side the repository is addressed by url.
        self.assertEqual(
            self.form_value("/nodes/Publication/W1", "Publication|MENTIONS_LINK|Repository"),
            "https://github.com/itmo/pauk")

    def test_a_repository_link_is_removed_from_the_publication_side(self):
        response = self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": self.csrf, "triple": "Publication|MENTIONS_LINK|Repository",
            "other_id": "https://github.com/itmo/pauk"})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1",
                          "https://github.com/itmo/pauk"), self.graph.relationships)

    def test_a_profile_link_is_removed_from_the_repository_side(self):
        self.assertEqual(
            self.form_value("/nodes/Repository/R1", "Repository|OWNED_BY|GitHubProfile"),
            "octocat")
        response = self.client.post("/nodes/Repository/rel/delete/R1", data={
            "csrf": self.csrf, "triple": "Repository|OWNED_BY|GitHubProfile",
            "other_id": "octocat"})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat"),
                         self.graph.relationships)

    def test_the_tombstone_stores_the_value_the_loader_compares(self):
        # Second-order fault: even a successful delete would be undone by
        # the next publish if the tombstone held an id, because the loader
        # compares it against the prepared row's url.
        self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": self.csrf, "triple": "Publication|MENTIONS_LINK|Repository",
            "other_id": "https://github.com/itmo/pauk"})
        (override,) = active_overrides(self.db)
        self.assertEqual(override["target_id"], "https://github.com/itmo/pauk")

    def test_an_id_matched_link_still_works(self):
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        self.graph.add("Person", "A1")
        self.assertEqual(
            self.form_value("/nodes/Person/A1", "Person|AUTHORED|Publication"), "W1")


class FieldNormalizationTest(unittest.TestCase):
    LEGACY_FIELDS = (
        ("Publication", "W9", "code_url", "N/A", "https://github.com/org/repo"),
        ("Person", "A9", "emails", False, '["author@example.org"]'),
        ("Publication", "W10", "funding", "unknown", '[{"funder":"RSF"}]'),
    )

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Publication", "W1", title="Paper", code_url=None, has_code=True)
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def submit(self, path="/nodes/Publication/W1", caption="Сохранить", **values):
        form = RenderedForms(self.client.get(path).text).with_button(caption)
        form["fields"].update(values)
        return self.client.post(form["action"], data=form["fields"])

    def test_undo_restores_legacy_field_values_exactly(self):
        for label, node_id, field, legacy, replacement in self.LEGACY_FIELDS:
            with self.subTest(label=label, field=field):
                self.graph.add(label, node_id, **{field: legacy})
                self.assertEqual(self.submit(f"/nodes/{label}/{node_id}", **{field: replacement}).status_code, 303)
                form = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
                response = self.client.post(form["action"], data=form["fields"])
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes[label, node_id][field], legacy)
                self.assertFalse(self.db[COLLECTION].find_one({"target_id": node_id})["active"])

    def test_failed_decision_write_restores_legacy_field_values_exactly(self):
        for label, node_id, field, legacy, replacement in self.LEGACY_FIELDS:
            with self.subTest(label=label, field=field):
                self.graph.add(label, node_id, **{field: legacy})
                with patch.object(nodes, "record_override", side_effect=AutoReconnect("failed before commit")):
                    response = self.submit(f"/nodes/{label}/{node_id}", **{field: replacement})
                self.assertEqual(response.status_code, 503)
                self.assertIn("граф возвращён как был", response.json()["detail"])
                self.assertEqual(self.graph.nodes[label, node_id][field], legacy)
                self.assertIsNone(self.db[COLLECTION].find_one({"target_id": node_id}))

    def test_failed_delete_restores_legacy_fields_and_relationships(self):
        self.graph.nodes["Publication", "W1"]["code_url"] = "N/A"
        self.graph.add("Person", "A1")
        edge = ("Person", "AUTHORED", "Publication", "A1", "W1")
        self.graph.relationships[edge] = {"is_corresponding": True}
        with patch.object(nodes, "record_override", side_effect=AutoReconnect("failed before commit")):
            response = self.submit(caption="Удалить", cascade="1")
        self.assertEqual(response.status_code, 503)
        self.assertIn("граф возвращён как был", response.json()["detail"])
        self.assertEqual(self.graph.nodes["Publication", "W1"]["code_url"], "N/A")
        self.assertEqual(self.graph.relationships[edge], {"is_corresponding": True})
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_deleted_legacy_node_can_be_restored_from_either_page(self):
        for caption in ("Восстановить", "отменить"):
            with self.subTest(caption=caption):
                self.graph.nodes["Publication", "W1"]["code_url"] = "N/A"
                self.assertEqual(self.submit(caption="Удалить").status_code, 303)
                path = "/nodes/Publication/W1" if caption == "Восстановить" else "/overrides"
                response = self.submit(path, caption)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes["Publication", "W1"]["code_url"], "N/A")
                self.assertFalse(self.db[COLLECTION].find_one({"target_id": "W1"})["active"])

    def test_a_saved_legacy_decision_is_reapplied_without_new_input_validation(self):
        record_override(self.db, "Publication", "W1", "set", {"code_url": "https://github.com/org/repo"})
        self.db[COLLECTION].update_one({"target_id": "W1"}, {"$set": {"fields.code_url": "N/A"}})
        result = apply_overrides(self.graph, self.db)
        self.assertEqual(result["overrides_applied"], 1)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["code_url"], "N/A")
        version = self.graph.nodes["Publication", "W1"]["updated_at"]
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_unchanged"], 1)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["updated_at"], version)

    def test_invalid_snapshot_fields_do_not_withdraw_the_decision(self):
        record_override(self.db, "Publication", "W1", "set", {"title": "Manual title"})
        self.db[COLLECTION].update_one({"target_id": "W1"}, {"$set": {
            "fields": {"removed_field": "manual"}, "auto_value": {"removed_field": "original"}}})
        before = dict(self.graph.nodes["Publication", "W1"])
        form = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        response = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.db[COLLECTION].find_one({"target_id": "W1"})["active"])
        self.assertEqual(self.graph.nodes["Publication", "W1"], before)

    def test_a_form_cannot_bypass_new_input_validation(self):
        response = self.submit(code_url="N/A", from_snapshot="1")
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.graph.nodes["Publication", "W1"]["code_url"])
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_unchanged_invalid_fields_do_not_block_editing_other_fields(self):
        cases = self.LEGACY_FIELDS + (
            ("Person", "A10", "emails", {"old": True}, '["new@example.org"]'),
            ("Repository", "R10", "topics", [False], '["science"]'),
        )
        for label, node_id, field, legacy, _ in cases:
            with self.subTest(label=label, field=field, legacy=legacy):
                self.graph.add(label, node_id, **{field: legacy})
                changed = "name_ru" if label == "Person" else "title" if label == "Publication" else "name"
                response = self.submit(f"/nodes/{label}/{node_id}", **{changed: "Edited"})
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes[label, node_id][field], legacy)
                self.assertEqual(self.db[COLLECTION].find_one({"target_id": node_id})["fields"], {changed: "Edited"})
                version = self.graph.nodes[label, node_id]["updated_at"]
                self.assertIn("unchanged=1", self.submit(f"/nodes/{label}/{node_id}").headers["location"])
                self.assertEqual(self.graph.nodes[label, node_id]["updated_at"], version)

    def test_a_stale_restore_form_cannot_withdraw_a_new_deletion(self):
        self.assertEqual(self.submit(caption="Удалить").status_code, 303)
        old = RenderedForms(self.client.get("/nodes/Publication/W1").text).with_button("Восстановить")
        self.assertEqual(self.client.post(old["action"], data=old["fields"]).status_code, 303)
        self.assertEqual(self.submit(title="New deletion").status_code, 303)
        self.assertEqual(self.submit(caption="Удалить").status_code, 303)
        response = self.client.post(old["action"], data=old["fields"])
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(("Publication", "W1"), self.graph.nodes)
        row = self.db[COLLECTION].find_one({"target_id": "W1"})
        self.assertTrue(row["active"])
        self.assertEqual(row["snapshot"]["title"], "New deletion")

    def test_undo_then_edit_again_does_not_make_the_old_undo_form_current(self):
        self.assertEqual(self.submit(code_url="https://github.com/org/first").status_code, 303)
        old = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        self.assertEqual(self.client.post(old["action"], data=old["fields"]).status_code, 303)
        self.assertEqual(self.submit(code_url="https://github.com/org/second").status_code, 303)
        self.assertEqual(self.client.post(old["action"], data=old["fields"]).status_code, 409)
        self.assertEqual(json.loads(self.graph.nodes["Publication", "W1"]["code_url"]), ["https://github.com/org/second"])
        self.assertTrue(self.db[COLLECTION].find_one({"target_id": "W1"})["active"])

    def test_every_declared_list_field_round_trips_and_rejects_wrong_item_types(self):
        for label, fields in NODE_LIST_FIELDS.items():
            for name, item_type in fields.items():
                with self.subTest(label=label, field=name):
                    node_id = f"list-{label}-{name}"
                    value = ["https://example.org/repo"] if name == "code_url" else ["value"] if item_type is str else [{}]
                    if label == "Publication":
                        self.graph.add(label, node_id, title="Existing publication")
                        response = self.submit(f"/nodes/{label}/{node_id}", **{name: json.dumps(value)})
                    else:
                        response = self.submit(
                            f"/nodes/{label}/new", "Создать", id=node_id,
                            **({"name": "Repository", "url": f"https://example.org/{node_id}"} if label == "Repository" else {}),
                            **{name: json.dumps(value)},
                        )
                    self.assertEqual(response.status_code, 303)
                    node = self.graph.nodes[label, node_id]
                    actual = json.loads(node[name]) if isinstance(node[name], str) else node[name]
                    self.assertEqual(actual, value)
                    before = dict(node)
                    invalid = "[false]" if item_type is str else '["not an object"]'
                    response = self.submit(f"/nodes/{label}/{node_id}", **{name: invalid})
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(self.graph.nodes[label, node_id], before)

    def test_unchanged_missing_repository_name_does_not_block_other_edits(self):
        for index, value in enumerate((None, "", "   ")):
            with self.subTest(name=value):
                node_id = f"legacy-repo-{index}"
                self.graph.add("Repository", node_id, name=value, description="Before")
                response = self.submit(f"/nodes/Repository/{node_id}", description="After")
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes["Repository", node_id]["name"], value)
                self.assertEqual(self.graph.nodes["Repository", node_id]["description"], "After")
                decision = self.db[COLLECTION].find_one({"target_id": node_id})
                self.assertEqual(decision["fields"], {"description": "After"})
                response = self.submit(f"/nodes/Repository/{node_id}", name="Recovered")
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes["Repository", node_id]["name"], "Recovered")

    def test_repository_form_cannot_clear_a_filled_name(self):
        self.graph.add("Repository", "named-repo", name="Keep", description="Before")
        before = dict(self.graph.nodes["Repository", "named-repo"])
        for value in ("", "   "):
            with self.subTest(name=value):
                response = self.submit("/nodes/Repository/named-repo", name=value, description="After")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.graph.nodes["Repository", "named-repo"], before)
                self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_repository_form_requires_a_name_on_creation(self):
        for index, value in enumerate(("", "   ")):
            with self.subTest(name=value):
                node_id = f"invalid-repo-{index}"
                response = self.submit("/nodes/Repository/new", "Создать", id=node_id,
                                       name=value, url="https://github.com/org/repo")
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(("Repository", node_id), self.graph.nodes)
                self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_a_publication_cannot_be_created_manually(self):
        response = self.submit(
            "/nodes/Publication/new", "Создать", id="W9", title="New paper",
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(("Publication", "W9"), self.graph.nodes)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_editing_github_accounts_updates_the_primary_and_survives_publish(self):
        self.graph.add("Person", "A1", github="project", github_accounts=["project", "personal", "other"])
        response = self.submit("/nodes/Person/A1", github_accounts='["personal","other","PERSONAL"]')
        self.assertEqual(response.status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        decision = self.db[COLLECTION].find_one({"target_id": "A1"})
        expected = {"github": "personal", "github_accounts": ["personal", "other"]}
        self.assertEqual(decision["fields"], expected)
        self.assertEqual({name: node[name] for name in expected}, expected)

        node.update(github="project", github_accounts=["project", "personal", "other"])
        apply_overrides(self.graph, self.db)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual({name: node[name] for name in expected}, expected)

        response = self.submit("/nodes/Person/A1", github="new-primary")
        self.assertEqual(response.status_code, 303)
        expected = {"github": "new-primary", "github_accounts": ["new-primary", "other"]}
        self.assertEqual(self.db[COLLECTION].find_one({"target_id": "A1"})["fields"], expected)
        self.graph.nodes["Person", "A1"].update(github="project", github_accounts=["project", "other"])
        apply_overrides(self.graph, self.db)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual({name: node[name] for name in expected}, expected)

        self.assertEqual(self.submit("/nodes/Person/A1", github="").status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["github"], "other")
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["other"])

    def test_scalar_only_github_decisions_preserve_new_accounts_and_can_be_undone(self):
        for index, replacement in enumerate((None, "replacement")):
            with self.subTest(replacement=replacement):
                node_id = f"A{index}"
                self.graph.add("Person", node_id, github="second", github_accounts=["second", "old"])
                record_override(self.db, "Person", node_id, SET, {"github": replacement},
                                auto_value={"github": "old"})
                expected = [replacement, "second"] if replacement else ["second"]

                for _ in range(2):
                    apply_overrides(self.graph, self.db)
                    node = self.graph.nodes["Person", node_id]
                    self.assertEqual(node["github"], expected[0])
                    self.assertEqual(node["github_accounts"], expected)

                undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
                self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
                node = self.graph.nodes["Person", node_id]
                self.assertEqual(node["github"], "second")
                self.assertEqual(node["github_accounts"], ["second", "old"])

    def test_undo_after_merge_restores_hidden_logins_from_both_people(self):
        for key, primary, other in (("A1", "first", "second"), ("A2", "third", "fourth")):
            self.graph.add("Person", key, github=primary, github_accounts=[primary, other])
            self.assertEqual(self.submit(f"/nodes/Person/{key}", github_accounts=f'["manual{key}"]').status_code, 303)
        merge_nodes(self.graph, "Person", "A2", "A1")
        apply_overrides(self.graph, self.db)
        apply_overrides(self.graph, self.db)
        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id="A1")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "second", "manualA2"])
        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id="A2")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github_accounts"], ["first", "second", "third", "fourth"])

    def test_republish_folded_author_respects_edit_and_withdrawal(self):
        primary = PreparedStore(self.db, "first")
        other = PreparedStore(self.db, "other")
        primary.write_models("persons", [Person(id="A1", is_itmo=True, github="first")])
        other.write_models("persons", [Person(id="A2", is_itmo=True, github="third",
                                             github_accounts=["third", "fourth"])])
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            for store in (primary, other):
                load.load_jsonl_group(Settings(), self.db, store.group)
            self.assertEqual(self.submit("/nodes/Person/A2", github_accounts='["manual"]').status_code, 303)
            merge_nodes(self.graph, "Person", "A2", "A1")
            other.write_models("persons", [Person(id="A2", is_itmo=True, github="third",
                                                 github_match={"withdrawn_logins": ["fourth"]})])
            for _ in range(2):
                load.load_jsonl_group(Settings(), self.db, other.group)
                self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "manual"])
        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id="A2")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "third"])

    def test_undo_after_a_partial_publish_keeps_accounts_from_another_group(self):
        primary = PreparedStore(self.db, "first")
        primary.write_models("persons", [
            Person(id="A1", is_itmo=True, github="first", github_accounts=["first", "second"]),
        ])
        other = PreparedStore(self.db, "other")
        other.write_models("persons", [
            Person(id="A2", is_itmo=True, github="third", github_accounts=["third"]),
        ])
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), self.db, primary.group)
            load.load_jsonl_group(Settings(), self.db, other.group)
            merge_nodes(self.graph, "Person", "A2", "A1")
            self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "second", "third"])
            self.assertEqual(self.submit("/nodes/Person/A1", github_accounts='["first"]').status_code, 303)
            load.load_jsonl_group(Settings(), self.db, primary.group)

        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "first")
        self.assertEqual(node["github_accounts"], ["first", "second", "third"])

        self.assertEqual(self.submit("/nodes/Person/A1", github_accounts='["second"]').status_code, 303)
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), self.db, other.group)
        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "first")
        self.assertEqual(node["github_accounts"], ["first", "second", "third"])

    def test_undo_after_repeated_publish_does_not_keep_a_manual_github_account_on_a_fold(self):
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models("persons", [
            Person(id="A1", is_itmo=True, github="old", github_accounts=["old", "second"], merged_ids=["A2"]),
        ])
        record_override(self.db, "Person", "A1", SET, {"github": "manual"}, auto_value={"github": "old"})
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            for _ in range(2):
                load.load_jsonl_group(Settings(), self.db, prepared.group)
                self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["manual", "second"])

            undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
            self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
            self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["old", "second"])
            load.load_jsonl_group(Settings(), self.db, prepared.group)
            self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["old", "second"])

    def test_undo_keeps_a_manual_github_account_later_confirmed_by_the_source(self):
        prepared = PreparedStore(self.db, "sample")
        author = Person(id="A1", is_itmo=True, github="old", github_accounts=["old"], merged_ids=["A2"])
        prepared.write_models("persons", [author])
        record_override(self.db, "Person", "A1", SET, {"github": "manual"}, auto_value={"github": "old"})
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), self.db, prepared.group)
            author.github_accounts.append("manual")
            prepared.write_models("persons", [author])
            load.load_jsonl_group(Settings(), self.db, prepared.group)

        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "old")
        self.assertEqual(node["github_accounts"], ["old", "manual"])

    def test_undo_keeps_the_published_source_when_it_now_matches_the_manual_account(self):
        prepared = PreparedStore(self.db, "sample")
        author = Person(id="A1", is_itmo=True, merged_ids=["A2"])
        apply_matches(author, [GitHubMatchResult(login="old")])
        prepared.write_models("persons", [author])
        record_override(self.db, "Person", "A1", SET, {"github": "manual"}, auto_value={"github": "old"})
        with (patch.object(load, "audited_client", return_value=self.graph),
              patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), self.db, prepared.group)
            withdraw_matches(author, {"old"})
            apply_matches(author, [GitHubMatchResult(login="manual")])
            prepared.write_models("persons", [author])
            load.load_jsonl_group(Settings(), self.db, prepared.group)

        undo = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
        self.assertEqual(self.client.post(undo["action"], data=undo["fields"]).status_code, 303)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "manual")
        self.assertEqual(node["github_accounts"], ["manual"])

    def test_a_plain_url_survives_editing_and_republishing(self):
        url = "https://github.com/be2rlab/QUORUM"
        response = self.submit(code_url=url)
        self.assertEqual(response.status_code, 303)
        node = self.graph.nodes["Publication", "W1"]
        self.assertIsInstance(node["code_url"], str)
        self.assertEqual(json.loads(node["code_url"]), [url])

        response = self.submit(title="Renamed paper")
        self.assertEqual(response.status_code, 303)
        decision = self.db[COLLECTION].find_one({"target_id": "W1"})
        self.assertEqual(decision["op"], SET)
        self.assertEqual(decision["fields"]["code_url"], node["code_url"])
        self.graph.nodes["Publication", "W1"]["code_url"] = None
        apply_overrides(self.graph, self.db)
        self.assertEqual(json.loads(self.graph.nodes["Publication", "W1"]["code_url"]), [url])

    def test_editing_accepts_one_url_or_a_json_list(self):
        for value, expected in (
            ("https://github.com/a/b", ["https://github.com/a/b"]),
            ('["https://github.com/a/b", "https://gitlab.com/c/d"]',
             ["https://github.com/a/b", "https://gitlab.com/c/d"]),
        ):
            with self.subTest(value=value):
                response = self.submit(code_url=value)
                self.assertEqual(response.status_code, 303)
                stored = self.graph.nodes["Publication", "W1"]["code_url"]
                self.assertIsInstance(stored, str)
                self.assertEqual(json.loads(stored), expected)
                self.assertEqual(self.db[COLLECTION].find_one()["fields"]["code_url"], stored)

    def test_clearing_the_field_and_resubmitting_the_form_are_safe(self):
        self.assertEqual(self.submit(code_url="https://github.com/a/b").status_code, 303)
        self.assertEqual(self.submit(code_url="").status_code, 303)
        self.assertIsNone(self.graph.nodes["Publication", "W1"]["code_url"])
        response = self.submit()
        self.assertIn("unchanged=1", response.headers["location"])

    def test_a_differently_formatted_list_is_not_a_new_edit(self):
        self.submit(code_url="https://github.com/a/b")
        version = self.graph.nodes["Publication", "W1"]["updated_at"]
        response = self.submit(code_url='[  "https://github.com/a/b"  ]')
        self.assertIn("unchanged=1", response.headers["location"])
        self.assertEqual(self.graph.nodes["Publication", "W1"]["updated_at"], version)

    def test_invalid_input_rejects_the_whole_edit_before_writing(self):
        before = dict(self.graph.nodes["Publication", "W1"])
        for value in ('["https://github.com/a/b", null]', '{"url":"https://github.com/a/b"}',
                      "javascript:alert(1)", "not a URL", '42', '["https://github.com/a/b"',
                      "https://github.com:abc/repo", "https://github.com:99999/repo"):
            with self.subTest(value=value):
                response = self.submit(code_url=value, title="Do not save")
                self.assertEqual(response.status_code, 400)
                self.assertIn("code_url", response.text)
                self.assertEqual(self.graph.nodes["Publication", "W1"], before)
                self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_other_nodes_keep_scalar_url_fields(self):
        for label, field in (("Person", "github"), ("Repository", "url"),
                             ("GitHubProfile", "html_url"), ("LinkCandidate", "url")):
            with self.subTest(label=label):
                self.graph.add(label, "X1", **{field: "https://github.com/old/repo"})
                response = self.submit(f"/nodes/{label}/X1", **{field: "https://github.com/new/repo"})
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes[label, "X1"][field], "https://github.com/new/repo")

    def test_native_lists_accept_single_values_and_json_for_each_node_type(self):
        for label, field, value in (("Person", "emails", "a@example.org"),
                                    ("Department", "name_variants", "Кафедра ИИ"),
                                    ("Publication", "pdf_urls", "https://example.org/paper.pdf"),
                                    ("Repository", "topics", "machine-learning")):
            for initial in (None, []):
                with self.subTest(label=label, initial=initial):
                    self.graph.add(label, "X1", **{field: initial})
                    response = self.submit(f"/nodes/{label}/X1", **{field: value})
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(self.graph.nodes[label, "X1"][field], [value])
                    response = self.submit(f"/nodes/{label}/X1", **{field: json.dumps([value, "second"])})
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(self.graph.nodes[label, "X1"][field], [value, "second"])

    def test_invalid_native_lists_do_not_change_the_graph_or_decisions(self):
        self.graph.add("Person", "A9", name_ru="Иван", emails=["first@example.org"])
        before = dict(self.graph.nodes["Person", "A9"])
        for value in ('["broken"', '{"email":"a@example.org"}', '["a@example.org", null]', '[42]'):
            with self.subTest(value=value):
                response = self.submit("/nodes/Person/A9", emails=value, name_ru="Do not save")
                self.assertEqual(response.status_code, 400)
                self.assertIn("emails", response.text)
                self.assertEqual(self.graph.nodes["Person", "A9"], before)
                self.assertIsNone(self.db[COLLECTION].find_one({"target_id": "A9"}))

    def test_creating_a_list_does_not_guess_a_number_or_boolean_from_its_text(self):
        for value in ("2024", "true"):
            with self.subTest(value=value):
                response = self.submit("/nodes/Repository/new", "Создать", id="R" + value,
                                       name="Repository", url=f"https://example.org/{value}", topics=value)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.nodes["Repository", "R" + value]["topics"], [value])

    def test_json_text_lists_keep_their_graph_format_and_unchanged_form_is_a_noop(self):
        value = '[{"funder":"Фонд", "grant_id":"42"}]'
        response = self.submit(funding=value)
        self.assertEqual(response.status_code, 303)
        stored = self.graph.nodes["Publication", "W1"]["funding"]
        self.assertIsInstance(stored, str)
        self.assertEqual(json.loads(stored), json.loads(value))
        response = self.submit()
        self.assertIn("unchanged=1", response.headers["location"])

    def test_untouched_pretty_json_is_not_recorded_as_an_edit(self):
        funding = '[\n  {"grant_id": "42", "funder": "Фонд"}\n]'
        self.graph.nodes["Publication", "W1"]["funding"] = funding
        response = self.submit(title="Changed title")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["funding"], funding)
        self.assertEqual(self.db[COLLECTION].find_one()["fields"], {"title": "Changed title"})

    def test_legacy_single_object_is_kept_when_editing_another_field(self):
        grant = {"funder": "Фонд", "grant_id": "42"}
        self.graph.nodes["Publication", "W1"]["funding"] = json.dumps(grant)
        response = self.submit(title="Changed title")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(json.loads(self.graph.nodes["Publication", "W1"]["funding"]), [grant])

    def test_nonfinite_numbers_in_structured_lists_are_rejected_before_writing(self):
        before = dict(self.graph.nodes["Publication", "W1"])
        for value in ('[{"funder":NaN}]', '[{"funder":Infinity}]', '[{"funder":-Infinity}]'):
            with self.subTest(value=value):
                response = self.submit(funding=value, title="Do not save")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.graph.nodes["Publication", "W1"], before)
                self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_clearing_a_native_list_does_not_save_an_empty_string(self):
        self.graph.add("Person", "A9", emails=["a@example.org"])
        self.assertEqual(self.submit("/nodes/Person/A9", emails="").status_code, 303)
        self.assertIsNone(self.graph.nodes["Person", "A9"]["emails"])
        self.assertIn("unchanged=1", self.submit("/nodes/Person/A9").headers["location"])


class FieldTypeTest(unittest.TestCase):
    """A form submits text for every box, including the untouched ones."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Repository", "R1", name="PAUK", stars_num=42,
                       has_readme=True, cited_urls=["https://a.test"])

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def submit(self, **over):
        """Send the form the way a browser does - every box, as text."""
        page = self.client.get("/nodes/Repository/R1").text
        form = RenderedForms(page).with_button("Сохранить")
        form["fields"].update(over)
        return self.client.post(form["action"], data=form["fields"])

    def test_untouched_fields_keep_their_types(self):
        # "42" is not 42, so an untouched count counted as an edit and was
        # written back as a string.
        self.submit(name="PAUK 2")
        node = self.graph.nodes[("Repository", "R1")]
        self.assertIsInstance(node["stars_num"], int)
        self.assertIsInstance(node["has_readme"], bool)
        self.assertIsInstance(node["cited_urls"], list)

    def test_only_the_edited_field_is_recorded(self):
        self.submit(name="PAUK 2")
        (override,) = list(self.db["graph_overrides"].find())
        self.assertEqual(list(override["fields"]), ["name"])

    def test_an_untouched_rendered_form_records_no_edit(self):
        response = self.submit()

        self.assertEqual(response.status_code, 303)
        self.assertIn("unchanged=1", response.headers["location"])
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_quotes_markup_and_line_breaks_in_a_list_survive_an_edit(self):
        values = ['Иван "Ivan" Петров', "O'Connor", '<script>alert("x")</script>',
                  "first\nsecond", 'https://a.test/?x=1&y="quoted"#section']
        self.graph.nodes[("Repository", "R1")]["cited_urls"] = values

        response = self.submit(name="PAUK 2")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["cited_urls"], values)

    def test_an_empty_list_stays_a_list(self):
        self.graph.nodes[("Repository", "R1")]["cited_urls"] = []

        response = self.submit(name="PAUK 2")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["cited_urls"], [])

    def test_text_that_looks_like_json_stays_text(self):
        value = '["PAUK", "ИТМО"]'
        self.graph.nodes[("Repository", "R1")]["name"] = value

        response = self.submit(stars_num="43")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["name"], value)

    def test_a_number_edited_by_hand_stays_a_number(self):
        self.submit(stars_num="43")
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["stars_num"], 43)

    def test_a_boolean_reads_the_words_a_person_would_type(self):
        self.submit(has_readme="false")
        self.assertIs(self.graph.nodes[("Repository", "R1")]["has_readme"], False)

    def test_a_list_is_given_as_json(self):
        self.submit(cited_urls='["https://a.test", "https://b.test"]')
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["cited_urls"],
                         ["https://a.test", "https://b.test"])

    def test_text_that_only_looks_like_a_number_is_left_alone(self):
        # The type comes from the field, not from the shape of the input:
        # a name of "2024" is a name.
        self.submit(name="2024")
        self.assertEqual(self.graph.nodes[("Repository", "R1")]["name"], "2024")

    def test_clearing_a_box_stores_nothing(self):
        self.submit(stars_num="")
        self.assertIsNone(self.graph.nodes[("Repository", "R1")]["stars_num"])

    def test_previously_empty_fields_take_their_types_from_the_model(self):
        self.graph.add("Publication", "W9", title="Paper", has_code=None, year=None)
        form = RenderedForms(self.client.get("/nodes/Publication/W9").text).with_button("Сохранить")
        response = self.client.post(form["action"], data={**form["fields"], "has_code": "false", "year": "2026"})
        self.assertEqual(response.status_code, 303)
        node = self.graph.nodes["Publication", "W9"]
        self.assertIs(node["has_code"], False)
        self.assertEqual(node["year"], 2026)
        fields = self.db[COLLECTION].find_one({"target_id": "W9"})["fields"]
        self.assertIs(fields["has_code"], False)
        self.assertEqual(fields["year"], 2026)

        self.graph.nodes["Repository", "R1"]["stars_num"] = None
        self.assertEqual(self.submit(stars_num="5").status_code, 303)
        stars = self.graph.nodes["Repository", "R1"]["stars_num"]
        ranks = dense_rank({"R1": stars, "R2": 1})
        self.assertGreater(ranks["R1"], ranks["R2"])
        self.assertEqual(self.db[COLLECTION].find_one({"target_id": "R1"})["fields"]["stars_num"], 5)

    def test_invalid_scalar_input_leaves_the_graph_and_decision_intact(self):
        before = dict(self.graph.nodes["Repository", "R1"])
        for name, value in (
            ("stars_num", "five"), ("stars_num", "5.5"), ("stars_num", str(2**63)),
            ("has_readme", "maybe"), ("has_readme", ""),
        ):
            with self.subTest(name=name, value=value):
                response = self.submit(**{name: value, "name": "Do not save"})
                self.assertEqual(response.status_code, 400)
                self.assertIn(name, response.json()["detail"])
                self.assertEqual(self.graph.nodes["Repository", "R1"], before)
                self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_unrelated_edits_leave_old_invalid_scalar_values_untouched(self):
        self.graph.nodes["Repository", "R1"]["stars_num"] = "42"
        self.graph.nodes["Repository", "R1"]["has_readme"] = "unknown"
        self.assertEqual(self.submit(name="PAUK 2").status_code, 303)
        self.assertEqual(self.graph.nodes["Repository", "R1"]["stars_num"], "42")
        self.assertEqual(self.graph.nodes["Repository", "R1"]["has_readme"], "unknown")
        self.assertEqual(self.db[COLLECTION].find_one()["fields"], {"name": "PAUK 2"})

    def test_dates_are_checked_and_saved_as_iso_text(self):
        for value in ("0", "86400", "1765152000", "42", "2026-02-31"):
            with self.subTest(value=value):
                response = self.submit(last_updated=value)
                self.assertEqual(response.status_code, 400)
                self.assertIn("last_updated", response.json()["detail"])
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)
        self.assertEqual(self.submit(last_updated="2026-12-08").status_code, 303)
        self.assertEqual(self.graph.nodes["Repository", "R1"]["last_updated"], "2026-12-08")
        self.assertEqual(self.db[COLLECTION].find_one()["fields"]["last_updated"], "2026-12-08")
        self.assertEqual(self.submit(last_updated="").status_code, 303)
        self.assertIsNone(self.graph.nodes["Repository", "R1"]["last_updated"])

    def test_a_new_person_validates_membership_and_timestamp_before_writing(self):
        form = RenderedForms(self.client.get("/nodes/Person/new").text).with_button("Создать")
        data = {**form["fields"], "id": "A9", "name_en": "New", "membership_status": "supported",
                "enriched_at": "2026-12-08T10:00:00Z"}
        for name, value in (("membership_status", "true"), ("membership_status", "unlisted"),
                            ("enriched_at", "1234567890"), ("enriched_at", "2026-12-08")):
            with self.subTest(name=name, value=value):
                response = self.client.post(form["action"], data={**data, name: value})
                self.assertEqual(response.status_code, 400)
                self.assertIn(name, response.json()["detail"])
        self.assertNotIn(("Person", "A9"), self.graph.nodes)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

        self.assertEqual(self.client.post(form["action"], data=data).status_code, 303)
        fields = self.db[COLLECTION].find_one()["fields"]
        for name in ("membership_status", "enriched_at"):
            self.assertEqual(self.graph.nodes["Person", "A9"][name], data[name])
            self.assertEqual(fields[name], data[name])

    def test_a_new_node_parses_model_fields_before_writing(self):
        form = RenderedForms(self.client.get("/nodes/Repository/new").text).with_button("Создать")
        data = {**form["fields"], "id": "R9", "name": "2024", "url": "https://example.org/R9",
                "stars_num": "7", "has_readme": "true"}
        invalid = self.client.post(form["action"], data={**data, "stars_num": "seven"})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("stars_num", invalid.json()["detail"])
        self.assertNotIn(("Repository", "R9"), self.graph.nodes)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

        self.assertEqual(self.client.post(form["action"], data=data).status_code, 303)
        node = self.graph.nodes["Repository", "R9"]
        self.assertEqual(node["stars_num"], 7)
        self.assertIs(node["has_readme"], True)
        self.assertEqual(node["name"], "2024")


class UrlAsIdTest(unittest.TestCase):
    """A LinkCandidate is identified by the address it was found at.

    That id carries slashes, and can carry "?" and "#" too, so every
    screen has to survive a node whose id is a URL: the routes match it
    with `{node_id:path}`, and the pages percent-encode it on the way out.
    """

    URL = "https://github.com/org/repo?ref=main#readme"

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("LinkCandidate", self.URL, url=self.URL, host="github.com")
        self.graph.add("Publication", "W1", title="Статья")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]
        self.path = quote(self.URL, safe="/")

    def test_the_search_links_to_a_page_that_opens(self):
        page = self.client.get("/nodes/LinkCandidate", params={"q": "github"}).text
        found = [href for href in re.findall(r'href="(/nodes/LinkCandidate/[^"]*)"', page)
                 if not href.endswith("/new")]
        self.assertTrue(found, "поиск не дал ссылки на узел")
        self.assertEqual(self.client.get(found[0]).status_code, 200)

    def test_the_id_is_encoded_in_the_link(self):
        # Unencoded, the browser reads "?ref=main" as a query and drops
        # the rest of the id before the request is even sent.
        page = self.client.get("/nodes/LinkCandidate", params={"q": "github"}).text
        self.assertIn("%3Fref%3Dmain%23readme", page)

    def test_the_page_opens(self):
        response = self.client.get(f"/nodes/LinkCandidate/{self.path}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("github.com", response.text)

    def test_editing_saves(self):
        seen = self.graph.nodes[("LinkCandidate", self.URL)]["updated_at"]
        response = self.client.post(f"/nodes/LinkCandidate/{self.path}", data={
            "csrf": self.csrf, "host": "gitlab.com", "url": self.URL, "seen_at": seen})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("LinkCandidate", self.URL)]["host"], "gitlab.com")

    def test_the_redirect_after_an_edit_opens(self):
        seen = self.graph.nodes[("LinkCandidate", self.URL)]["updated_at"]
        response = self.client.post(f"/nodes/LinkCandidate/{self.path}", data={
            "csrf": self.csrf, "host": "gitlab.com", "url": self.URL, "seen_at": seen})
        self.assertEqual(self.client.get(response.headers["location"]).status_code, 200)

    def test_deleting_works(self):
        response = self.client.post(f"/nodes/LinkCandidate/delete/{self.path}",
                                    data={"csrf": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("LinkCandidate", self.URL), self.graph.nodes)

    def test_restoring_works(self):
        self.client.post(f"/nodes/LinkCandidate/delete/{self.path}", data={"csrf": self.csrf})
        form = RenderedForms(self.client.get(f"/nodes/LinkCandidate/{self.path}").text).with_button("Восстановить")
        response = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(response.status_code, 303)
        self.assertIn(("LinkCandidate", self.URL), self.graph.nodes)

    def test_linking_and_unlinking_work(self):
        triple = "Publication|MENTIONS_LINK|LinkCandidate"
        self.client.post("/nodes/Publication/rel/add/W1", data={
            "csrf": self.csrf, "triple": triple, "other_id": self.URL})
        self.assertEqual(len(self.graph.relationships), 1)
        self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": self.csrf, "triple": triple, "other_id": self.URL})
        self.assertEqual(len(self.graph.relationships), 0)

    def test_an_action_is_not_read_as_part_of_the_id(self):
        # The path converter is greedy: with the action at the end,
        # "/rel/delete" went to the node-delete route, which read it as a
        # node called "W1/rel" and answered that no such node exists.
        triple = "Publication|MENTIONS_LINK|LinkCandidate"
        self.client.post("/nodes/Publication/rel/add/W1", data={
            "csrf": self.csrf, "triple": triple, "other_id": self.URL})
        response = self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": self.csrf, "triple": triple, "other_id": self.URL})
        self.assertEqual(response.status_code, 303)
        self.assertIn(("Publication", "W1"), self.graph.nodes)
        self.assertIsNone(self.db[COLLECTION].find_one({"_id": "node:Publication:W1/rel"}))

    def test_an_address_ending_in_delete_is_still_a_node(self):
        ending = "https://example.org/api/delete"
        self.graph.add("LinkCandidate", ending, url=ending, host="example.org")
        response = self.client.get(f"/nodes/LinkCandidate/{quote(ending, safe='/')}")
        self.assertEqual(response.status_code, 200)


class VanishedRecordTest(unittest.TestCase):
    """Saving a form whose record was deleted meanwhile.

    read_node has to sit inside the try, so NotFound is handled and the save does not answer 500
    instead of saying what happened.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иван Петров")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_the_save_is_answered_not_crashed(self):
        self.graph.nodes.pop(("Person", "A1"))
        response = self.client.post("/nodes/Person/A1",
                                    data={"csrf": self.csrf, "name_ru": "Иван"})
        self.assertEqual(response.status_code, 303)

    def test_it_lands_on_the_record_s_own_page(self):
        self.graph.nodes.pop(("Person", "A1"))
        response = self.client.post("/nodes/Person/A1",
                                    data={"csrf": self.csrf, "name_ru": "Иван"})
        self.assertEqual(response.headers["location"], "/nodes/Person/A1")

    def test_nothing_is_recorded_as_a_decision(self):
        self.graph.nodes.pop(("Person", "A1"))
        self.client.post("/nodes/Person/A1", data={"csrf": self.csrf, "name_ru": "Иван"})
        self.assertEqual(list(active_overrides(self.db)), [])


class UnlinkFromTheTargetTest(unittest.TestCase):
    """Two links address their target by something other than an id.

    Seen from the target's own page the other end is the *source*, which is
    addressed by id - and the target is addressed by its url or its login,
    not by the id the page is opened under. Getting either side wrong finds
    no edge and the link cannot be removed at all.
    """

    URL = "https://github.com/org/repo"

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Publication", "W1", title="Статья")
        self.graph.add("Repository", "R1", url=self.URL, name="repo")
        self.graph.add("GitHubProfile", "G1", login="octocat")
        self.graph.relationships[
            ("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL)] = {}
        self.graph.relationships[
            ("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat")] = {}
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def form_on(self, label, node_id, triple):
        """The unlink form the page renders for one edge, as it would be sent.

        Picked by its triple: a node has several edges, and taking whichever
        form comes first tests a different one than intended.
        """
        page = self.client.get(f"/nodes/{label}/{node_id}").text
        for form in RenderedForms(page).forms:
            if "/rel/delete/" in form["action"] and form["fields"].get("triple", "").split("|", 1)[-1] == triple:
                return form["action"], form["fields"]
        raise AssertionError(f"на странице нет формы отвязывания для {triple}")

    def test_the_form_offers_the_source_id_not_a_missing_property(self):
        _, fields = self.form_on("Repository", "R1", "Publication|MENTIONS_LINK|Repository")
        self.assertEqual(fields["other_id"], "W1")

    def test_unlinking_a_url_matched_link_from_the_target(self):
        action, fields = self.form_on("Repository", "R1", "Publication|MENTIONS_LINK|Repository")
        response = self.client.post(action, data={**fields, "csrf": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL),
                         self.graph.relationships)

    def test_unlinking_a_login_matched_link_from_the_target(self):
        action, fields = self.form_on("GitHubProfile", "G1", "Repository|OWNED_BY|GitHubProfile")
        response = self.client.post(action, data={**fields, "csrf": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Repository", "OWNED_BY", "GitHubProfile", "R1", "octocat"),
                         self.graph.relationships)

    def test_the_decision_blocks_the_repository_id_while_the_form_uses_its_url(self):
        action, fields = self.form_on("Repository", "R1", "Publication|MENTIONS_LINK|Repository")
        self.client.post(action, data={**fields, "csrf": self.csrf})
        self.assertEqual(
            tombstoned_relationships(self.db),
            {("Publication", "MENTIONS_LINK", "Repository", "W1", "R1")})

    def test_an_empty_match_field_is_refused_rather_than_silently_missing(self):
        # Posted straight at the route rather than read off the page: the
        # graph keeps the edge on the node itself, while the double here
        # stores it against the match value, so clearing `url` hides the
        # row in the double although a real graph would still show it.
        self.graph.nodes[("Repository", "R1")]["url"] = None
        response = self.client.post("/nodes/Repository/rel/delete/R1", data={
            "csrf": self.csrf, "triple": "Publication|MENTIONS_LINK|Repository",
            "other_id": "W1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("url", response.json()["detail"])


class UnaddressableIdTest(unittest.TestCase):
    """An id the panel could create and then never open again."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def create(self, node_id):
        return self.client.post("/nodes/Person/new",
                                data={"csrf": self.csrf, "id": node_id, "name_ru": "Иван"})

    def test_a_line_break_is_refused(self):
        self.assertEqual(self.create("A1\nвторая строка").status_code, 400)
        self.assertEqual(self.graph.nodes, {})

    def test_a_tab_is_refused(self):
        self.assertEqual(self.create("A1\tX").status_code, 400)

    def test_an_ordinary_id_still_works(self):
        self.assertEqual(self.create("A1").status_code, 303)
        self.assertIn(("Person", "A1"), self.graph.nodes)

    def test_a_url_is_still_a_fine_id(self):
        # LinkCandidate ids are addresses; only control characters are out.
        response = self.client.post(
            "/nodes/LinkCandidate/new",
            data={"csrf": self.csrf, "id": "https://a.example/b?c=1", "url": "https://a.example/b"})
        self.assertEqual(response.status_code, 303)


class TwoStoresOneChangeTest(unittest.TestCase):
    """Neo4j and Mongo are two databases with no transaction across them.

    A change to the graph is only protected by a decision in Mongo. If the
    decision cannot be written, the change is left in the graph unrecorded
    and the next publish quietly takes it back - the edit reverts, the
    deleted record returns. Two guards: refuse early when Mongo is not
    answering at all, and put the graph back when it fails in between.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иванов И.", name_en="I. Ivanov")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False,
                                 raise_server_exceptions=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one(
            {"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def seen(self):
        return self.graph.nodes[("Person", "A1")]["updated_at"]

    def edit(self):
        return self.client.post("/nodes/Person/A1", data={
            "csrf": self.csrf, "name_ru": "Пётр Иванов", "seen_at": self.seen()})

    @staticmethod
    def unreachable(*args, **kwargs):
        raise AutoReconnect("mongo is not answering")

    def mongo_is_down(self):
        return patch.object(type(self.db.client.admin), "command", self.unreachable)

    def mongo_dies_mid_request(self):
        return patch.object(nodes, "record_override", self.unreachable)

    def test_a_dead_mongo_is_refused_before_the_graph_is_touched(self):
        with self.mongo_is_down():
            response = self.edit()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов И.")

    def test_the_refusal_says_what_is_wrong(self):
        with self.mongo_is_down():
            self.assertIn("Mongo", self.edit().json()["detail"])

    def test_an_edit_is_taken_back_when_the_decision_cannot_be_written(self):
        with self.mongo_dies_mid_request():
            response = self.edit()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов И.")

    def test_nothing_is_left_behind_in_the_decisions(self):
        with self.mongo_dies_mid_request():
            self.edit()
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_a_deletion_is_taken_back_too(self):
        # Without the tombstone the next publish brings the record back
        # anyway; undoing it at once is the difference between a record
        # that never went and one that reappears a week later.
        with self.mongo_dies_mid_request():
            response = self.client.post("/nodes/Person/delete/A1", data={"csrf": self.csrf})
        self.assertEqual(response.status_code, 503)
        self.assertIn(("Person", "A1"), self.graph.nodes)

    def test_the_deleted_record_comes_back_with_its_fields(self):
        with self.mongo_dies_mid_request():
            self.client.post("/nodes/Person/delete/A1", data={"csrf": self.csrf})
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_en"], "I. Ivanov")

    def test_an_undo_that_also_fails_says_so_plainly(self):
        # Both stores gone. Nothing can be done about the graph, and the
        # message has to say that rather than claim it was put back.
        with self.mongo_dies_mid_request(), \
                patch.object(nodes, "update_node",
                             side_effect=[{"updated_at": "after"}, MutationError("no")]):
            response = self.edit()
        self.assertEqual(response.status_code, 503)
        self.assertIn("не откатилась", response.json()["detail"])

    def test_an_ordinary_edit_still_goes_through(self):
        response = self.edit()
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Пётр Иванов")
        self.assertEqual(self.db[COLLECTION].count_documents({}), 1)

    def save_with_reply_failure(self, *, lost_reply=False, failed_readback=False):
        collection = self.db[COLLECTION]
        original_find = collection.find_one
        written = False
        form = RenderedForms(self.client.get("/nodes/Person/A1").text).with_button("Сохранить")
        form["fields"]["name_ru"] = "Пётр Иванов"

        def after_write(original):
            def call(*args, **kwargs):
                nonlocal written
                result = original(*args, **kwargs)
                written = True
                if lost_reply:
                    raise AutoReconnect("reply lost after commit")
                return result
            return call

        def read(*args, **kwargs):
            if written and failed_readback:
                raise AutoReconnect("cannot read the committed decision")
            return original_find(*args, **kwargs)

        with patch.object(collection, "update_one", after_write(collection.update_one)), \
                patch.object(collection, "find_one_and_update",
                             after_write(collection.find_one_and_update)), \
                patch.object(collection, "find_one", read):
            return self.client.post(form["action"], data=form["fields"])

    def test_a_post_write_read_failure_cannot_turn_a_saved_edit_into_a_rejection(self):
        response = self.save_with_reply_failure(failed_readback=True)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Пётр Иванов")
        (row,) = active_overrides(self.db)
        self.assertEqual(row["fields"]["name_ru"], "Пётр Иванов")
        self.assertEqual(row["auto_value"]["name_ru"], "Иванов И.")

    def test_a_lost_write_reply_is_confirmed_without_undoing_the_graph(self):
        response = self.save_with_reply_failure(lost_reply=True)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Пётр Иванов")
        (row,) = active_overrides(self.db)
        self.assertEqual(row["auto_value"]["name_ru"], "Иванов И.")

    def test_an_unverifiable_write_reports_uncertainty_and_keeps_the_graph(self):
        response = self.save_with_reply_failure(lost_reply=True, failed_readback=True)

        self.assertEqual(response.status_code, 503)
        self.assertIn("не подтвердила", response.json()["detail"])
        self.assertNotIn("граф возвращён", response.json()["detail"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Пётр Иванов")
        (row,) = active_overrides(self.db)
        self.assertEqual(row["fields"]["name_ru"], "Пётр Иванов")

    def test_a_confirmed_failed_atomic_write_rolls_back_without_leaving_a_decision(self):
        form = RenderedForms(self.client.get("/nodes/Person/A1").text).with_button("Сохранить")
        form["fields"]["name_ru"] = "Пётр Иванов"
        with patch.object(self.db[COLLECTION], "find_one_and_update",
                          side_effect=AutoReconnect("failed before commit")):
            response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иванов И.")
        self.assertEqual(active_overrides(self.db), [])

    def test_exhausted_contention_reports_conflict_after_rolling_back(self):
        form = RenderedForms(self.client.get("/nodes/Person/A1").text).with_button("Сохранить")
        form["fields"]["name_ru"] = "Пётр Иванов"
        with patch.object(nodes, "record_override", side_effect=DecisionWriteConflict("busy")):
            response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 409)
        self.assertIn("Обновите карточку", response.json()["detail"])
        self.assertNotIn("Mongo не ответила", response.json()["detail"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иванов И.")
        self.assertEqual(active_overrides(self.db), [])


class NodeDeleteRollbackTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.url = "https://github.com/team/code?x=1&y=2"
        self.candidate = "https://code.example/tool?a=1&b=2#readme"
        for label, node_id, props in (
                ("Person", "A1", {"name_ru": "Иван", "emails": ["a@example.org"]}),
                ("Person", "A2", {"name_en": "Anna"}),
                ("Publication", "W1", {"title": "Paper", "versions": '[{"id": "W1"}]'}),
                ("Publication", "W2", {"title": "Other paper"}),
                ("Repository", "R1", {"url": self.url}),
                ("GitHubProfile", "GH1", {"login": "owner", "name": "Owner"}),
                ("Department", "D1", {"name_en": "Department"}),
                ("Department", "D2", {"name_en": "Other department"}),
                ("Organization", "O1", {"name_en": "University"}),
                ("LinkCandidate", self.candidate, {"url": self.candidate})):
            self.graph.add(label, node_id, **props)
        self.graph.relationships = {
            ("Person", "AUTHORED", "Publication", "A1", "W1"):
                {"position": 2, "affiliation": "ИТМО", "is_corresponding": False},
            ("Person", "AUTHORED", "Publication", "A2", "W2"): {"position": 1},
            ("Person", "CONTRIBUTED_TO", "Repository", "A1", "R1"): {"role": "owner"},
            ("Publication", "MENTIONS_LINK", "Repository", "W1", self.url):
                {"context": ["Код & данные", ""], "page_number": [0, 2], "is_relevant": False},
            ("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", self.candidate): {},
            ("Repository", "IMPLEMENTS", "Publication", "R1", "W1"): {},
            ("Repository", "OWNED_BY", "GitHubProfile", "R1", "owner"): {},
            ("Department", "PART_OF", "Department", "D1", "D2"): {},
            ("Department", "PART_OF", "Department", "D2", "D1"): {},
            ("Department", "PART_OF", "Department", "D1", "D1"): {},
            ("Department", "PART_OF", "Organization", "D1", "O1"): {},
        }
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def delete_form(self, label="Publication", node_id="W1", cascade=True):
        address = f"/nodes/{label}/{quote(node_id, safe='/')}"
        form = RenderedForms(self.client.get(address).text).with_button("Удалить")
        if cascade:
            form["fields"]["cascade"] = "1"
        return form

    def test_failed_cascade_restores_all_edges_and_their_properties(self):
        before_nodes = deepcopy(self.graph.nodes)
        before_edges = deepcopy(self.graph.relationships)
        for label, node_id in (
                ("Person", "A1"), ("Publication", "W1"), ("Repository", "R1"),
                ("GitHubProfile", "GH1"), ("Department", "D1"), ("Organization", "O1"),
                ("LinkCandidate", self.candidate)):
            with self.subTest(label=label, node_id=node_id):
                self.graph.nodes = deepcopy(before_nodes)
                self.graph.relationships = deepcopy(before_edges)
                target_keys = {node_id}
                if label == "Repository":
                    target_keys.add(self.url)
                elif label == "GitHubProfile":
                    target_keys.add("owner")
                remaining = {edge: props for edge, props in before_edges.items()
                             if not ((edge[0] == label and edge[3] == node_id)
                                     or (edge[2] == label and edge[4] in target_keys))}
                form = self.delete_form(label, node_id)

                def unreachable(*args, label=label, node_id=node_id, remaining=remaining, **kwargs):
                    self.assertNotIn((label, node_id), self.graph.nodes)
                    self.assertEqual(self.graph.relationships, remaining)
                    raise AutoReconnect("mongo is not answering")

                with patch.object(nodes, "record_override", unreachable):
                    response = self.client.post(form["action"], data=form["fields"])

                self.assertEqual(response.status_code, 503)
                self.assertIn("граф возвращён как был", response.json()["detail"])
                self.assertEqual(self.graph.relationships, before_edges)
                for key, props in before_nodes.items():
                    self.assertEqual(
                        {k: v for k, v in self.graph.nodes[key].items() if k != "updated_at"},
                        {k: v for k, v in props.items() if k != "updated_at"})
                self.assertEqual(active_overrides(self.db), [])

    def test_delete_without_cascade_leaves_the_connected_node_untouched(self):
        before_nodes, before_edges = deepcopy(self.graph.nodes), deepcopy(self.graph.relationships)
        form = self.delete_form(cascade=False)

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.graph.nodes, before_nodes)
        self.assertEqual(self.graph.relationships, before_edges)
        self.assertEqual(active_overrides(self.db), [])

    def test_successful_cascade_still_removes_the_node_and_its_edges(self):
        form = self.delete_form()

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertNotIn(("Publication", "W1"), self.graph.nodes)
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                         self.graph.relationships)
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["op"], "delete")
        self.assertEqual(decision["snapshot"]["title"], "Paper")

    def test_failure_to_restore_an_edge_reports_an_incomplete_rollback(self):
        form = self.delete_form()
        with patch.object(nodes, "record_override", side_effect=AutoReconnect("down")), \
                patch.object(nodes, "create_relationship", side_effect=MutationError("edge is gone")):
            response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 503)
        self.assertIn("не откатилась", response.json()["detail"])
        self.assertIn(("Publication", "W1"), self.graph.nodes)
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                         self.graph.relationships)

    def test_an_unknown_edge_type_is_refused_before_deleting(self):
        self.graph.relationships[("Person", "LEGACY_REL", "Publication", "A1", "W1")] = {}
        before_nodes, before_edges = deepcopy(self.graph.nodes), deepcopy(self.graph.relationships)
        form = self.delete_form()

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.graph.nodes, before_nodes)
        self.assertEqual(self.graph.relationships, before_edges)
        self.assertEqual(active_overrides(self.db), [])

    def test_an_edge_without_its_target_key_is_refused_before_deleting(self):
        del self.graph.nodes["Repository", "R1"]["url"]
        before_nodes, before_edges = deepcopy(self.graph.nodes), deepcopy(self.graph.relationships)
        form = self.delete_form()

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.graph.nodes, before_nodes)
        self.assertEqual(self.graph.relationships, before_edges)
        self.assertEqual(active_overrides(self.db), [])


class RelationshipRestoreTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.add("Publication", "W1", title="Paper")
        self.graph.add("Repository", "R1", url="https://github.com/team/code?x=1&y=2")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def cases(self):
        authored = ("Person", "AUTHORED", "Publication", "A1", "W1")
        mentions = ("Publication", "MENTIONS_LINK", "Repository", "W1",
                    "https://github.com/team/code?x=1&y=2")
        author_props = {"position": 2, "affiliation": "ИТМО", "affiliation_source": "openalex",
                        "is_corresponding": False}
        link_props = {"context": ["Код & данные", ""], "page_number": [0, 2],
                      "pdf_id": ["", "pdf-1"], "is_relevant": False, "llm_confidence": 0.0}
        return (
            ("/nodes/Person/A1", authored, author_props),
            ("/nodes/Publication/W1", authored, author_props),
            ("/nodes/Publication/W1", mentions, link_props),
            ("/nodes/Repository/R1", mentions, link_props),
            ("/nodes/Person/A1", authored, {}),
        )

    def test_failed_unlink_restores_properties_from_either_card(self):
        for card, edge, props in self.cases():
            with self.subTest(card=card, edge=edge, props=props):
                self.graph.relationships = {edge: dict(props)}
                form = RenderedForms(self.client.get(card).text).with_button("отвязать")
                with patch.object(nodes, "record_relationship_override",
                                  side_effect=AutoReconnect("mongo is not answering")):
                    response = self.client.post(form["action"], data=form["fields"])

                self.assertEqual(response.status_code, 503)
                self.assertEqual(self.graph.relationships[edge], props)
                self.assertEqual(active_overrides(self.db), [])

    def test_unlink_then_undo_restores_properties_from_the_stored_snapshot(self):
        for card, edge, props in self.cases():
            with self.subTest(card=card, edge=edge, props=props):
                self.db[COLLECTION].delete_many({})
                self.graph.relationships = {edge: dict(props)}
                form = RenderedForms(self.client.get(card).text).with_button("отвязать")
                response = self.client.post(form["action"], data=form["fields"])
                self.assertEqual(response.status_code, 303)
                self.assertNotIn(edge, self.graph.relationships)
                (decision,) = active_overrides(self.db)
                self.assertEqual(decision.get("snapshot"), props)

                form = RenderedForms(self.client.get("/overrides").text).with_button("отменить")
                response = self.client.post(form["action"], data=form["fields"])

                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.graph.relationships[edge], props)
                self.assertEqual(active_overrides(self.db), [])

    def test_unlink_snapshot_excludes_db_owned_timestamps(self):
        card, edge, props = self.cases()[0]
        self.graph.relationships[edge] = {
            **props, "created_at": DateTime(2026, 8, 1), "updated_at": DateTime(2026, 8, 2)}
        form = RenderedForms(self.client.get(card).text).with_button("отвязать")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        (decision,) = active_overrides(self.db)
        self.assertEqual(decision["snapshot"], props)

    def test_unlink_of_an_edge_removed_since_rendering_records_no_decision(self):
        card, edge, props = self.cases()[0]
        self.graph.relationships[edge] = dict(props)
        form = RenderedForms(self.client.get(card).text).with_button("отвязать")
        del self.graph.relationships[edge]

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 404)
        self.assertEqual(active_overrides(self.db), [])
        self.assertEqual(self.graph.relationships, {})


class EveryWritePathIsGuardedTest(unittest.TestCase):
    """Each route compensates a graph write if recording its decision fails."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иванов И.")
        self.graph.add("Publication", "W1", title="Статья")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False,
                                 raise_server_exceptions=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one(
            {"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    @staticmethod
    def unreachable(*args, **kwargs):
        raise AutoReconnect("mongo is not answering")

    def test_unlinking_puts_the_link_back(self):
        edge = ("Person", "AUTHORED", "Publication", "A1", "W1")
        self.graph.relationships[edge] = {}
        with patch.object(nodes, "record_relationship_override", self.unreachable):
            response = self.client.post("/nodes/Person/rel/delete/A1", data={
                "csrf": self.csrf, "triple": "Person|AUTHORED|Publication",
                "other_id": "W1"})
        self.assertEqual(response.status_code, 503)
        self.assertIn(edge, self.graph.relationships)

    def test_creating_takes_the_new_node_away_again(self):
        # Without its creation claim the next prune could remove the node.
        with patch.object(nodes, "record_override", self.unreachable):
            response = self.client.post("/nodes/Person/new", data={
                "csrf": self.csrf, "id": "A9", "name_ru": "Новый"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(("Person", "A9"), self.graph.nodes)

    def test_restoring_takes_the_record_away_again(self):
        record_override(self.db, "Person", "A2", "delete", actor="user:roman",
                        snapshot={"name_ru": "Петров"})
        form = RenderedForms(self.client.get("/nodes/Person/A2").text).with_button("Восстановить")
        with patch.object(nodes, "deactivate_override", self.unreachable):
            response = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)

    def test_an_undo_that_would_tear_out_links_refuses_and_says_so(self):
        # Somebody attached the record while this was going on. Undoing
        # would take their links with it, so it does not.
        record_override(self.db, "Person", "A2", "delete", actor="user:roman",
                        snapshot={"name_ru": "Петров"})
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A2", "W1")] = {}
        form = RenderedForms(self.client.get("/nodes/Person/A2").text).with_button("Восстановить")
        with patch.object(nodes, "deactivate_override", self.unreachable):
            response = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(response.status_code, 503)
        self.assertIn("не откатилась", response.json()["detail"])

    def test_linking_takes_the_link_away_again(self):
        # The link is claimed as somebody's decision, so there is a second
        # write to fail - and an unclaimed link is one a prune removes.
        with patch.object(nodes, "record_relationship_override", self.unreachable):
            response = self.client.post("/nodes/Person/rel/add/A1", data={
                "csrf": self.csrf, "triple": "Person|AUTHORED|Publication",
                "other_id": "W1"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                         self.graph.relationships)


class HandMadeIsClaimedTest(unittest.TestCase):
    """What a person adds has to be distinguishable from what a run left.

    Publishing never removes a node or an edge it has no row for, so there is nothing to reapply. A prune
    removes what no row explains, and then "no row explains it" covers both a leftover and somebody's
    deliberate work.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.add("Publication", "W1", title="paper")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one(
            {"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def claims(self):
        return [(row.get("kind", "node"), row["op"], row["target_id"])
                for row in self.db[COLLECTION].find({"active": True})]

    def test_a_record_somebody_typed_in_is_claimed(self):
        self.client.post("/nodes/Person/new", data={"csrf": self.csrf, "id": "A9"})
        self.assertEqual(self.claims(), [("node", CREATE, "A9")])

    def test_a_link_somebody_made_is_claimed(self):
        self.client.post("/nodes/Person/rel/add/A1", data={
            "csrf": self.csrf, "triple": "Person|AUTHORED|Publication", "other_id": "W1"})
        self.assertEqual(self.claims(), [("rel", LINK, "W1")])

    def test_a_claim_is_not_an_instruction(self):
        # apply_overrides must not read "somebody added this link" as
        # "remove this link", which is what the only other kind of
        # relationship decision means.
        self.client.post("/nodes/Person/rel/add/A1", data={
            "csrf": self.csrf, "triple": "Person|AUTHORED|Publication", "other_id": "W1"})
        apply_overrides(self.graph, self.db)
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.graph.relationships)

    def test_a_claimed_record_keeps_its_fields_through_a_reapply(self):
        self.client.post("/nodes/Person/new",
                         data={"csrf": self.csrf, "id": "A9", "name_ru": "Новый"})
        self.graph.nodes[("Person", "A9")]["name_ru"] = "Затёрли"
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Person", "A9")]["name_ru"], "Новый")

    def test_a_record_with_no_fields_is_still_claimed(self):
        # An id and nothing else is a legitimate record to invent, and a
        # "set" decision with no fields is refused, so the claim has to be
        # writable without fields.
        self.client.post("/nodes/LinkCandidate/new", data={"csrf": self.csrf, "id": "L9"})
        self.assertEqual(self.claims(), [("node", CREATE, "L9")])

    def test_editing_the_record_leaves_it_claimed(self):
        self.client.post("/nodes/Person/new", data={"csrf": self.csrf, "id": "A9"})
        self.client.post("/nodes/Person/A9", data={"csrf": self.csrf, "name_ru": "Правка"})
        self.assertEqual(self.claims(), [("node", CREATE, "A9")])

    def test_and_the_decisions_page_offers_no_undo_for_it(self):
        # An edit must not turn the claim into an undoable "set": the undo
        # would take the claim with it and the next prune would remove the record.
        self.client.post("/nodes/Person/new", data={"csrf": self.csrf, "id": "A9"})
        self.client.post("/nodes/Person/A9", data={"csrf": self.csrf, "name_ru": "Правка"})
        self.assertNotIn('action="/overrides/undo"', self.client.get("/overrides").text)

    def test_a_forged_undo_of_the_claim_is_refused(self):
        self.client.post("/nodes/Person/new", data={"csrf": self.csrf, "id": "A9"})
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": CREATE,
            "label": "Person", "target_id": "A9"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.claims(), [("node", CREATE, "A9")])
