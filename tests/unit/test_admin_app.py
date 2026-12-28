import os
import re
import struct
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient
from neo4j.exceptions import AuthError as Neo4jAuthError
from neo4j.exceptions import ServiceUnavailable, SessionExpired, TransientError
from neo4j.time import DateTime
from pymongo.errors import AutoReconnect, ExecutionTimeout

from pauk.admin import app as app_module
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key, set_active
from pauk.admin.deps import stamp
from pauk.graph import audit
from pauk.settings import Settings
from tests.support.graph import FakePanelGraph
from tests.unit.admin_case import build_panel
from tests.unit.admin_forms import RenderedForms, form_data


class HeadLinks(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.links = {}
        self.feed(page.split("</head>", 1)[0])

    def handle_starttag(self, tag, attrs):
        if tag == "link":
            link = dict(attrs)
            self.links[link.get("rel")] = link.get("href")


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="admin")
        create_user(self.db, "guest", "hunter2", role="viewer")
        # follow_redirects off: a redirect to /login is itself the answer
        # under test, and following it hides which status came back.
        self.client = TestClient(build_panel(self.db), follow_redirects=False)

    def sign_in(self, login="roman", password="hunter2"):
        return self.client.post("/login", data={"login": login, "password": password})

    def test_the_panel_is_closed_without_a_session(self):
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_browser_login_returns_to_the_requested_page_with_filters(self):
        target = "/audit?entity_type=Person&entity_id=A1"
        redirect = self.client.get(target, headers={"accept": "text/html"})
        self.assertEqual(redirect.status_code, 303)
        page = self.client.get(redirect.headers["location"])
        self.assertEqual(page.status_code, 200)
        form = RenderedForms(page.text).with_button("Войти")
        self.assertEqual(form["fields"]["next"], target)

        response = self.client.post(form["action"], data=form_data(form, login="roman", password="hunter2"))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], target)

    def test_the_login_refuses_to_bounce_anywhere_but_this_site(self):
        # Otherwise ?next=https://evil.example turns the login into an
        # open redirect wearing our address.
        for target in ("https://evil.example", "//evil.example", "http://evil.example/x"):
            response = self.client.post(
                "/login", data={"login": "roman", "password": "hunter2", "next": target})
            self.assertEqual(response.headers["location"], "/", target)

    def test_an_invented_cookie_does_not_open_it(self):
        self.client.cookies.set(COOKIE, "made-up")
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_signing_in_sets_a_cookie_and_lets_the_panel_open(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 303)
        self.assertIn(COOKIE, response.cookies)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_the_session_cookie_is_hidden_from_scripts(self):
        header = self.sign_in().headers["set-cookie"]
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)

    def test_a_wrong_password_gives_401_and_no_cookie(self):
        response = self.sign_in(password="nope")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(COOKIE, response.cookies)

    def test_the_login_page_never_says_which_half_was_wrong(self):
        # The page shows one fixed sentence, so a wrong password and a
        # login that does not exist are indistinguishable from outside.
        wrong = self.sign_in(password="nope").text
        missing = self.sign_in(login="nobody").text
        self.assertIn("Неверный логин или пароль", wrong)
        self.assertEqual(wrong, missing)
        self.assertNotIn("no such user", wrong)

    def test_a_signed_in_user_is_sent_away_from_the_login_page(self):
        self.sign_in()
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")

    def test_logging_out_drops_the_session_row_as_well_as_the_cookie(self):
        token = self.sign_in().cookies[COOKIE]
        csrf = self.db[SESSIONS].find_one({"_id": session_key(token)})["csrf"]
        self.client.post("/logout", data={"csrf": csrf})
        self.assertEqual(
            self.db[SESSIONS].count_documents({"_id": session_key(token)}), 0)
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_a_session_stops_working_the_moment_the_account_is_blocked(self):
        self.sign_in()
        self.assertEqual(self.client.get("/").status_code, 200)
        set_active(self.db, "roman", False)
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_a_viewer_gets_in_and_is_shown_as_read_only(self):
        self.sign_in(login="guest")
        body = self.client.get("/").text
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertIn("viewer", body)

    def test_login_assets_are_served_without_a_session(self):
        page = self.client.get("/login")
        self.assertEqual(page.status_code, 200)
        links = HeadLinks(page.text).links
        css = Path(app_module.__file__).parent / "static" / "panel.css"
        self.assertEqual(links.get("stylesheet"), f"/static/panel.css?v={int(css.stat().st_mtime)}")
        self.assertEqual(links.get("icon"), "/assets/icons/pauk-frame.png")

        def asset(path, mime):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(response.headers["content-type"].split(";")[0], mime, path)
            return response.content

        asset(links["stylesheet"], "text/css")
        self.assertEqual(asset(links["icon"], "image/png"), asset("/favicon.ico", "image/png"))

    def test_stylesheet_url_changes_when_the_file_is_updated(self):
        with tempfile.TemporaryDirectory() as root:
            css = Path(root) / "static" / "panel.css"
            css.parent.mkdir()
            css.touch()
            with patch.object(app_module, "__file__", str(Path(root) / "app.py")):
                before = HeadLinks(self.client.get("/login").text).links["stylesheet"]
                updated = int(css.stat().st_mtime) + 10
                os.utime(css, (updated, updated))
                after = HeadLinks(self.client.get("/login").text).links["stylesheet"]
            self.assertNotEqual(before, after)
            self.assertEqual(after, f"/static/panel.css?v={updated}")

    def test_overview_uses_the_same_stylesheet_and_icon_as_login(self):
        login = HeadLinks(self.client.get("/login").text).links
        self.sign_in()
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        overview = HeadLinks(page.text).links
        for rel in ("stylesheet", "icon"):
            self.assertIn(rel, login)
            self.assertEqual(overview.get(rel), login[rel])
        assets = set(re.findall(r"/assets/[\w./-]+", page.text))
        for path in sorted(assets | {overview["stylesheet"], "/favicon.ico"}):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_the_admin_port_serves_nothing_else_from_the_map(self):
        # Only the two asset paths are mounted. Mounting the whole web
        # directory would put the map's data dump on the admin port too.
        for path in ("/assets/graph-data.js", "/assets/index.html", "/assets/style.css"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_the_overview_says_how_the_work_is_going(self):
        # Four pages answer four questions; the first page answers them at
        # once, or nobody looks until something has already gone wrong.
        from pauk.jobs import store
        from pauk.jobs.models import JobKind
        from pauk.storage import review
        review.record_held(self.db, [{
            "status": "held", "person_a": "A1", "name_a": "A", "person_b": "A2",
            "name_b": "B", "shared_coauthors": 0, "shared_departments": 0,
            "shared_fields": [],
            "held_because": ["identical name with nothing corroborating it"]}])
        store.mark_present(self.db, "worker-1")
        # The health snapshot keeps its time as text, unlike a job's, and a
        # page that ran it through the date filter crashed on the real data.
        from pauk.admin import health
        health.save(self.db, {"checks": [{"status": "fail"}, {"status": "ok"}]})
        job = store.enqueue(self.db, JobKind.MAP, {"public": True})
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        self.sign_in()
        body = self.client.get("/").text
        self.assertIn("пересборка карты", body)
        self.assertIn("вопрос ждёт ответа", body)
        self.assertIn("воркер работает", body)
        self.assertNotIn("воркер не работает", body)
        self.assertNotIn("ничего не запущено", body)
        self.assertIn("1 проверка не прошла", self.health_summary(body))

    @staticmethod
    def health_summary(body):
        card = body.rsplit('href="/health"', 1)[1].split("</a>")[0]
        return " ".join(re.sub(r"<[^>]+>", " ", card).split())

    def test_checks_that_did_not_run_are_not_reported_as_fine(self):
        from pauk.admin import health
        health.save(self.db, {"checks": [{"status": "error"}, {"status": "ok"}]})
        self.sign_in()
        card = self.health_summary(self.client.get("/").text)
        self.assertIn("1 проверка не выполнилась", card)
        self.assertNotIn("всё в порядке", card)

    def test_overview_shows_an_idle_pipeline_and_offline_worker(self):
        self.sign_in()
        body = self.client.get("/").text
        self.assertIn("воркер не работает", body)
        self.assertIn("ничего не запущено", body)
        # Zero is not a count to agree with: "0 вопросов ждут" is a page
        # talking about nothing, and the card says so instead.
        self.assertIn("вопросов не осталось", body)

    def test_font_files_have_valid_woff2_headers(self):
        for part in ("latin", "cyrillic", "cyrillic-ext"):
            with self.subTest(part=part):
                response = self.client.get(f"/assets/fonts/golos-text-{part}.woff2")
                self.assertEqual(response.status_code, 200)
                signature, _, length, tables = struct.unpack(">4sIIH", response.content[:14])
                self.assertEqual(signature, b"wOF2")
                self.assertEqual(length, len(response.content))
                self.assertGreater(tables, 0)
                self.assertLess(tables, 100)

    def test_the_panel_offers_no_way_to_create_an_account(self):
        # Accounts come from `pauk admin user add` only; a registration
        # route would be a way in past the shell.
        routes = {getattr(route, "path", "") for route in self.client.app.routes}
        self.assertNotIn("/register", routes)
        self.assertNotIn("/signup", routes)


class ServiceErrorsTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="admin")
        self.app = build(Settings(neo4j_password="test", admin_secure_cookie=False), self.db)
        self.graph = FakePanelGraph()
        self.client = TestClient(self.app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.graph_patch = patch.object(self.app.state.graph, "audited", return_value=self.graph)
        self.graph_patch.start()
        self.addCleanup(self.graph_patch.stop)

    def test_missing_audit_permissions_show_an_explanation(self):
        with patch.object(self.app.state.graph, "audited",
                          side_effect=PermissionError("/private/internal/audit")):
            response = self.client.get("/nodes/Person", headers={"accept": "text/html"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("журнал", response.text)
        self.assertNotIn("/private/internal/audit", response.text)

    def test_graph_failure_during_a_read_is_a_503_response(self):
        for error in (ServiceUnavailable, SessionExpired, TransientError, Neo4jAuthError):
            with (self.subTest(error=error.__name__),
                  patch.object(self.graph, "list_nodes", side_effect=error("private details"))):
                response = self.client.get("/nodes/Person", headers={"accept": "text/html"})
                self.assertEqual(response.status_code, 503)
                self.assertIn("Neo4j", response.text)
                self.assertNotIn("private details", response.text)

    def test_mongo_failure_on_each_tab_does_not_leak_an_internal_error(self):
        for path, target in (("/audit", "pauk.admin.feed.entries"),
                             ("/overrides", "pauk.admin.decisions.count_in_force"),
                             ("/review", "pauk.storage.review.count"),
                             ("/health", "pauk.admin.health.latest"),
                             ("/jobs", "pauk.jobs.store.count")):
            with self.subTest(path=path), patch(target, side_effect=AutoReconnect("private details")):
                response = self.client.get(path, headers={"accept": "text/html"})
                self.assertEqual(response.status_code, 503)
                self.assertIn("MongoDB", response.text)
                self.assertNotIn("private details", response.text)

    def test_a_tab_recovers_after_a_temporary_read_failure(self):
        with patch("pauk.admin.feed.entries", side_effect=AutoReconnect("temporary")):
            self.assertEqual(self.client.get("/audit").status_code, 503)
        self.assertEqual(self.client.get("/audit").status_code, 200)

    def test_an_unreachable_mongo_during_error_rendering_still_returns_a_page(self):
        with (patch("pauk.admin.feed.entries", side_effect=ExecutionTimeout("private details")),
              patch("pauk.admin.app.read_session", side_effect=AutoReconnect("still down"))):
            response = self.client.get("/audit", headers={"accept": "text/html"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("MongoDB", response.text)
        self.assertNotIn("private details", response.text)

    def test_non_browser_clients_get_a_json_error(self):
        with patch.object(self.graph, "list_nodes", side_effect=ServiceUnavailable("private details")):
            response = self.client.get("/nodes/Person", headers={"accept": "application/json"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Neo4j", response.json()["detail"])
        self.assertNotIn("private details", response.text)

    def test_missing_audit_permissions_do_not_close_mongo_only_review(self):
        with patch.object(self.app.state.graph, "audited", side_effect=PermissionError("audit")):
            response = self.client.get("/review")
        self.assertEqual(response.status_code, 200)

    def test_unexpected_programming_errors_are_not_reported_as_an_outage(self):
        with (patch("pauk.admin.feed.entries", side_effect=TypeError("bad application code")),
              self.assertRaisesRegex(TypeError, "bad application code")):
            self.client.get("/audit")


class GraphUnavailableTest(unittest.TestCase):
    """What the panel does when Neo4j is not configured or not running."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="admin")
        # No NEO4J_PASSWORD: exactly the state a fresh checkout is in.
        self.client = TestClient(build_panel(self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def test_a_missing_password_is_503_not_500(self):
        response = self.client.get("/nodes/Person")
        self.assertEqual(response.status_code, 503)

    def test_a_browser_is_told_what_is_wrong_in_words(self):
        response = self.client.get("/nodes/Person", headers={"accept": "text/html"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Сервис временно недоступен", response.text)
        self.assertIn("NEO4J_PASSWORD", response.text)

    def test_the_parts_that_do_not_need_the_graph_keep_working(self):
        # Signing in and the overview read Mongo only, so an unreachable
        # graph must not lock people out of the panel entirely.
        self.assertEqual(self.client.get("/").status_code, 200)


class OverviewTest(unittest.TestCase):
    """The overview page and what the number beside a label means."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="admin")
        self.client = TestClient(build_panel(self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def test_the_overview_opens_even_with_no_graph(self):
        # Counting needs Neo4j; the page must not depend on it.
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Граф не отвечает", response.text)

    def test_labels_are_listed_and_link_to_their_search(self):
        body = self.client.get("/").text
        for label in ("Person", "Repository", "GitHubProfile"):
            self.assertIn(f'href="/nodes/{label}"', body)

    def test_both_numbers_are_labelled_so_neither_is_guessed_at(self):
        # A bare "Person 34" would read as thirty-four people when it is the
        # field count, so both numbers are spelled out.
        from unittest import mock

        from pauk.admin.deps import plural
        from pauk.graph.mutations import NODE_FIELDS
        counts = dict.fromkeys(NODE_FIELDS, 0)
        counts["Person"] = 3
        with mock.patch.object(self.client.app.state.graph, "audited"), \
             mock.patch("pauk.admin.app.count_nodes", return_value=counts):
            body = " ".join(self.client.get("/").text.split())
        # The number sits in its own span, so match around the markup.
        self.assertIn(">3</span> узла", body)
        self.assertIn(">0</span> узлов", body)
        # Read off the registry, not written out: a field added to the
        # pipeline would otherwise fail a test about labelling numbers.
        fields = len(NODE_FIELDS["Person"])
        self.assertIn(f"{fields} {plural(fields, 'поле', 'поля', 'полей')}", body)

    def test_the_numbers_agree_with_the_noun(self):
        from pauk.admin.deps import plural
        self.assertEqual(plural(1, "узел", "узла", "узлов"), "узел")
        self.assertEqual(plural(2, "узел", "узла", "узлов"), "узла")
        self.assertEqual(plural(5, "узел", "узла", "узлов"), "узлов")
        self.assertEqual(plural(11, "узел", "узла", "узлов"), "узлов")
        self.assertEqual(plural(21, "узел", "узла", "узлов"), "узел")

    def test_a_graph_timestamp_reads_as_a_date(self):
        moment = datetime(2026, 9, 23, 18, 23, 56, tzinfo=UTC)
        self.assertEqual(stamp(DateTime.from_native(moment)), f"{moment.astimezone():%d.%m.%Y %H:%M}")
        self.assertEqual(stamp("A5000009339"), "A5000009339")
        self.assertEqual(stamp(None), "")

    def test_the_overview_asks_the_driver_not_to_wait_or_retry(self):
        # Retries suit a batch job: the driver backs off for tens of seconds
        # on an unreachable host, and a page rendered for a person cannot.
        from pauk.admin.app import COUNT_TIMEOUT
        self.assertLessEqual(COUNT_TIMEOUT, 5)

    def test_a_graph_that_errors_does_not_take_the_overview_down(self):
        from unittest import mock
        with mock.patch.object(self.client.app.state.graph, "audited",
                               side_effect=OSError("no route to host")):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Граф не отвечает", response.text)

    def test_a_graph_that_answers_raises_no_alarm(self):
        from unittest import mock

        from pauk.graph.mutations import NODE_FIELDS
        with mock.patch.object(self.client.app.state.graph, "audited"), \
             mock.patch("pauk.admin.app.count_nodes", return_value=dict.fromkeys(NODE_FIELDS, 0)):
            body = self.client.get("/").text
        self.assertNotIn("Граф не отвечает", body)

    def test_header_links_to_the_overview_and_all_sections(self):
        header = self.client.get("/").text.split("<header>")[1].split("</header>")[0]
        for path in ("/", "/audit", "/overrides", "/review", "/suggestions", "/health", "/jobs"):
            with self.subTest(path=path):
                self.assertIn(f'href="{path}"', header)


class ActorContextTest(unittest.TestCase):
    """Naming the actor must survive FastAPI's thread pool."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1", "name_ru": "Иван"}
        self.client = TestClient(build_panel(self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def test_a_request_through_the_graph_leaves_no_error_behind(self):
        # A generator dependency is entered and resumed in different
        # contexts, so resetting a contextvar token across that boundary
        # raises "created in a different Context" - after the response has
        # already been sent, which is why it only ever showed in the log.
        from unittest import mock
        with mock.patch.object(self.client.app.state.graph, "audited",
                               return_value=self.graph):
            response = self.client.get("/nodes/Person/A1")
        self.assertEqual(response.status_code, 200)

    def test_the_edit_is_recorded_under_the_signed_in_user(self):
        from unittest import mock
        token = self.client.cookies[COOKIE]
        csrf = self.db[SESSIONS].find_one({"_id": session_key(token)})["csrf"]
        with mock.patch.object(self.client.app.state.graph, "audited",
                               return_value=self.graph):
            self.client.post("/nodes/Person/A1", data={"csrf": csrf, "name_ru": "Пётр"})
        (override,) = list(self.db["graph_overrides"].find())
        self.assertEqual(override["actor"], "user:roman")

    def test_the_client_is_told_who_is_editing(self):
        # The name has to reach the client itself. A contextvar set in the
        # dependency is invisible in the route - it runs in another
        # context - and every entry came out as "unknown".
        from unittest import mock
        with mock.patch.object(self.client.app.state.graph, "audited",
                               return_value=self.graph) as opened:
            self.client.get("/nodes/Person/A1")
        _, options = opened.call_args
        self.assertEqual(options["actor"], "user:roman")
        self.assertEqual(options["source"], "admin-ui")

    def test_setting_the_actor_twice_does_not_raise(self):
        # What the block form could not do here: leave one scope and enter
        # another from a different context.
        with audit.actor_context("outer"):
            audit.set_actor("user:one", source="admin-ui")
            audit.set_actor("user:two", source="admin-ui")
            self.assertEqual(audit._actor_var.get(), "user:two")


class SharedDriverTest(unittest.TestCase):
    """One driver for the service, opened once and closed once.

    Routes are sync and run in a threadpool, so the first requests arrive together: without a lock each
    builds its own driver and the losers' connection pools stay open. The wrappers deliberately do not
    close the driver, so exactly one place must.
    """

    def setUp(self):
        self.built, self.closed = [], []
        test = self

        class RecordingShared:
            def __init__(self, *args, **kwargs):
                test.built.append(self)

            def audited(self, **who):
                return object()

            def close(self):
                test.closed.append(self)

        self.patch = patch.object(app_module, "SharedGraph", RecordingShared)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_only_one_driver_is_built_under_a_burst(self):
        lazy = app_module._LazyGraph(Settings(), None)
        start = threading.Barrier(8)

        def hit():
            start.wait()
            lazy.audited(actor="user:roman", source="admin-ui")

        threads = [threading.Thread(target=hit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.built), 1)

    def test_the_driver_is_closed_when_the_service_stops(self):
        db = mongomock.MongoClient()["pauk_test"]
        application = build_panel(db)
        application.state.graph.audited(actor="user:roman", source="admin-ui")
        with TestClient(application):
            pass
        self.assertEqual(len(self.closed), 1)

    def test_stopping_without_ever_touching_the_graph_is_fine(self):
        db = mongomock.MongoClient()["pauk_test"]
        with TestClient(build_panel(db)):
            pass
        self.assertEqual(self.built, [])


class LogoutIsAFormLikeAnyOtherTest(unittest.TestCase):
    """Logout checks the CSRF token the template sends.

    Logging somebody out from another site is a nuisance rather than a
    loss, but a guard that looks present and is not is worse than none.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.client = TestClient(build_panel(self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def sessions(self):
        return self.db[SESSIONS].count_documents({})

    def test_a_forged_logout_is_refused(self):
        self.assertEqual(self.client.post("/logout", data={"csrf": "чужой"}).status_code, 403)
        self.assertEqual(self.sessions(), 1)

    def test_a_logout_with_no_token_is_refused(self):
        self.assertEqual(self.client.post("/logout").status_code, 403)
        self.assertEqual(self.sessions(), 1)

    def test_the_real_form_still_works(self):
        self.assertEqual(self.client.post("/logout", data={"csrf": self.csrf}).status_code, 303)
        self.assertEqual(self.sessions(), 0)

    def test_the_page_sends_the_token(self):
        self.assertIn('action="/logout"', self.client.get("/").text)


if __name__ == "__main__":
    unittest.main()
