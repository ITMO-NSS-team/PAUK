import re
import unittest
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import unquote

import mongomock
from fastapi.testclient import TestClient

from pauk.admin import deps
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
from pauk.jobs import locks, store
from pauk.jobs.models import GRAPH, JobKind, JobState, now
from pauk.jobs.worker import STEPS, Worker
from pauk.pipeline.person_resolution import PersonResolutionLimitExceeded
from pauk.settings import Settings
from pauk.storage.naming import group_name
from tests.unit.test_admin_nodes import FakePanelGraph


class JobsPageTest(unittest.TestCase):
    """The queue and the history, read-only.

    The page lets a person looking at a field tell whether a publish is rewriting it.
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

    def finished(self, kind=JobKind.PUBLISH, payload=None, result=None, actor="user:roman"):
        job = store.enqueue(self.db, kind, payload or {"group": "2024"}, actor=actor)
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        store.finish(self.db, job.id, result or {"rows_persons": 12})
        return job

    def under_way(self, kind=JobKind.MAP, payload=None):
        job = store.enqueue(self.db, kind, payload or {"seed": 42})
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        return job

    def test_an_empty_page_says_so(self):
        page = self.client.get("/jobs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("задач ещё не было", page.text.lower())

    def test_the_page_says_nobody_is_taking_jobs(self):
        # The buttons queue work silently, and "nothing is happening" looked
        # exactly like "no worker was ever started".
        page = self.client.get("/jobs").text
        self.assertIn("Воркер не работает", page)
        self.assertIn("pauk admin worker", page)

    def test_and_says_so_when_one_is_there(self):
        store.mark_present(self.db, "worker-1")
        page = self.client.get("/jobs").text
        self.assertIn("Воркер работает", page)
        self.assertNotIn("Воркер не работает", page)

    def test_a_worker_that_stopped_saying_so_does_not_count(self):
        # The mark is refreshed every few seconds; a stale one belongs to a
        # process that is gone, and showing it would be worse than nothing.
        self.db[store.WORKERS].insert_one({
            "_id": "worker-1",
            "seen_at": now() - timedelta(seconds=store.PRESENT_SECONDS + 5)})
        self.assertIn("Воркер не работает", self.client.get("/jobs").text)

    def test_a_worker_that_left_takes_its_mark_with_it(self):
        store.mark_present(self.db, "worker-1")
        store.mark_gone(self.db, "worker-1")
        self.assertIn("Воркер не работает", self.client.get("/jobs").text)

    def test_a_finished_run_shows_its_counts(self):
        self.finished(result={"rows_persons": 12})
        page = self.client.get("/jobs").text
        self.assertIn("rows_persons", page)
        self.assertIn("12", page)

    def test_a_failed_run_shows_why(self):
        job = store.enqueue(self.db, JobKind.DEDUP, {})
        store.fail(self.db, job.id, "ServiceUnavailable: нет связи")
        self.assertIn("нет связи", self.client.get("/jobs").text)

    def test_worker_shows_person_resolution_limit_in_job_result(self):
        def dedup(*_args):
            raise PersonResolutionLimitExceeded("__graph__", pending=24738, cached=253, limit=20000)

        for kind, title in (
            (JobKind.PIPELINE, "Пайплайн остановлен на этапе дедупликации авторов."),
            (JobKind.DEDUP, "Дедупликация авторов остановлена."),
        ):
            with self.subTest(kind=kind):
                payload = {"group": "2026"} if kind == JobKind.PIPELINE else {}
                job = store.enqueue(self.db, kind, payload)
                with patch.dict(STEPS, {kind: dedup}), self.assertLogs("pauk.jobs.worker", level="ERROR") as logs:
                    Worker(Settings(), self.db, name="worker-1").run_once()
                saved = store.read(self.db, job.id)
                self.assertEqual(saved.state, JobState.FAILED)
                self.assertEqual(saved.error, (
                    f"{title}\n"
                    "Пар без ответа в кэше: 24 738\n"
                    "Лимит пар: 20 000\n"
                    "Ответов из кэша: 253\n"
                    "Пары этого этапа в LLM не отправлялись."
                ))
                self.assertIn(saved.error, self.client.get("/jobs").text)
                self.assertIn("__graph__", logs.output[0])
                self.assertIn("PAUK_PERSON_RESOLUTION_MAX_PAIRS=20000", logs.output[0])

    def test_a_run_under_way_is_shown_apart(self):
        # Above the history and not in date order: a run in progress is
        # what the page is opened for, and a later job may already be done.
        self.under_way()
        page = self.client.get("/jobs").text
        self.assertIn("Сейчас", page)
        self.assertIn("пересборка карты", page)

    def test_the_kinds_are_named_in_words(self):
        self.finished(kind=JobKind.PUBLISH)
        self.assertIn("публикация", self.client.get("/jobs").text)

    def test_the_history_can_be_filtered_by_state(self):
        self.finished()
        job = store.enqueue(self.db, JobKind.DEDUP, {})
        store.fail(self.db, job.id, "boom")
        page = self.client.get("/jobs", params={"state": "failed"}).text
        self.assertIn("boom", page)
        self.assertNotIn("rows_persons", page)

    def test_the_history_can_be_filtered_by_who_asked(self):
        self.finished(actor="user:roman")
        self.finished(actor="user:petrov", result={"rows_departments": 3})
        page = self.client.get("/jobs", params={"actor": "user:petrov"}).text
        self.assertIn("rows_departments", page)
        self.assertNotIn("rows_persons", page)

    def test_the_pager_keeps_the_filter(self):
        for _ in range(store.PAGE + 5):
            self.finished(actor="user:roman")
        page = self.client.get("/jobs", params={"actor": "user:roman"}).text
        link = re.search(r'href="(/jobs\?page=2[^"]*)"', page)
        self.assertIsNotNone(link, "нет ссылки на вторую страницу")
        self.assertIn("actor=user%3Aroman", link.group(1))

    def test_a_viewer_may_read_it(self):
        # Whether a publish is under way explains what somebody is looking
        # at; that is not a privilege.
        create_user(self.db, "petrov", "hunter2", role="viewer")
        client = TestClient(build(Settings(), self.db), follow_redirects=False)
        client.post("/login", data={"login": "petrov", "password": "hunter2"})
        self.assertEqual(client.get("/jobs").status_code, 200)

    def test_signing_in_is_required(self):
        client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.assertEqual(client.get("/jobs", headers={"accept": "application/json"}).status_code,
                         401)

    def test_the_page_is_linked_from_every_screen(self):
        self.assertIn('href="/jobs"', self.client.get("/").text)


#: The steady part of the warning banner: the wording around it is edited
#: often, and a test matching the whole line breaks on every rewrite.
BANNER = "переписывается"


class GraphBusyBannerTest(unittest.TestCase):
    """The strip that warns an editor, on whatever page they are on.

    It warns and does not block: the edit goes through, and if the publish covers it the disagreement
    shows up on the decisions screen.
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

    def start(self, kind=JobKind.PUBLISH, payload=None):
        job = store.enqueue(self.db, kind, payload or {"group": "2024"})
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        return job

    def test_nothing_is_shown_when_the_graph_is_free(self):
        self.assertNotIn(BANNER, self.client.get("/nodes/Person/A1").text)

    def test_it_warns_on_a_node_page(self):
        self.start()
        self.assertIn(BANNER, self.client.get("/nodes/Person/A1").text)

    def test_it_names_the_kind_of_run(self):
        self.start(kind=JobKind.MAP, payload={})
        self.assertIn("Идёт пересборка карты", self.client.get("/nodes/Person/A1").text)

    def test_it_shows_up_on_pages_that_know_nothing_about_jobs(self):
        # The strip lives in the layout, so every screen warns, including
        # ones that know nothing about jobs.
        self.start()
        for path in ("/", "/audit", "/overrides", "/nodes/Person"):
            with self.subTest(path=path):
                self.assertIn(BANNER, self.client.get(path).text)

    def test_a_collection_run_does_not_warn(self):
        # It holds its group, not the graph. Editing a node is unaffected.
        self.start(kind=JobKind.COLLECT, payload={"group": "2024", "work_id": "W1"})
        self.assertNotIn(BANNER, self.client.get("/nodes/Person/A1").text)

    def test_it_goes_away_when_the_run_ends(self):
        job = self.start()
        store.finish(self.db, job.id, {})
        self.assertNotIn(BANNER, self.client.get("/nodes/Person/A1").text)

    def test_the_edit_still_goes_through(self):
        self.start()
        seen = self.graph.nodes[("Person", "A1")]["updated_at"]
        response = self.client.post("/nodes/Person/A1", data={
            "csrf": self.csrf, "name_ru": "Пётр Иванов", "seen_at": seen})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Пётр Иванов")

    def test_a_queue_that_cannot_be_read_costs_the_strip_not_the_page(self):
        from pymongo.errors import PyMongoError
        self.start()
        broken = self.db[store.COLLECTION].find

        def fail(*args, **kwargs):
            raise PyMongoError("the queue is unreadable")

        self.db[store.COLLECTION].find = fail
        try:
            page = self.client.get("/nodes/Person/A1")
        finally:
            self.db[store.COLLECTION].find = broken
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(BANNER, page.text)

    def test_it_is_the_graph_job_that_is_named(self):
        self.start(kind=JobKind.COLLECT, payload={"group": "2024", "work_id": "W1"})
        self.start(kind=JobKind.PUBLISH)
        page = self.client.get("/nodes/Person/A1").text
        self.assertIn("Идёт публикация", page)
        self.assertEqual(store.running(self.db, resource=GRAPH)[0].kind, JobKind.PUBLISH)


class SchedulingTest(unittest.TestCase):
    """Putting a run in the queue from the panel.

    The form writes a document and nothing else: the worker does the work,
    so there is no ordering to get wrong here - the run was either asked
    for or it was not.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.db.publications.insert_one({"id": "W1", "groups": ["2024"]})
        create_user(self.db, "chief", "hunter2", role="admin")
        create_user(self.db, "petrov", "hunter2", role="editor")
        create_user(self.db, "ivanov", "hunter2", role="viewer")
        self.app = build(Settings(), self.db)
        self.app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client, self.csrf = self.sign_in("chief")

    def sign_in(self, login):
        client = TestClient(self.app, follow_redirects=False)
        client.post("/login", data={"login": login, "password": "hunter2"})
        csrf = self.db[SESSIONS].find_one({"_id": session_key(client.cookies[COOKIE])})["csrf"]
        return client, csrf

    def post(self, client=None, csrf=None, **data):
        client = client or self.client
        return client.post("/jobs", data={"csrf": csrf or self.csrf, **data})

    def refused(self, **data):
        """The complaint a mis-filled form comes back with.

        A wrong period sends somebody back to the form with everything they
        typed still there, not to a page with a status code on it - so the
        answer is a redirect carrying the reason, not a 400.
        """
        response = self.post(**data)
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("problem=", location)
        return unquote(location.split("problem=")[1])

    def test_an_admin_can_publish(self):
        self.assertEqual(self.post(kind="publish", group="2024").status_code, 303)
        self.assertEqual(store.count(self.db), 1)

    def test_the_job_records_who_asked(self):
        self.post(kind="publish", group="2024")
        self.assertEqual(store.recent(self.db)[0].actor, "user:chief")

    def test_an_editor_may_not_start_a_run(self):
        # Editing one record is a change somebody can look at and undo; a
        # publish rewrites the whole graph.
        client, csrf = self.sign_in("petrov")
        self.assertEqual(self.post(client, csrf, kind="dedup").status_code, 403)
        self.assertEqual(store.count(self.db), 0)

    def test_a_viewer_may_not_either(self):
        client, csrf = self.sign_in("ivanov")
        self.assertEqual(self.post(client, csrf, kind="dedup").status_code, 403)

    def test_only_an_admin_is_offered_the_forms(self):
        # By the form, not by the word on its button: the line telling
        # anybody how to start the worker carries that word too.
        self.assertIn('action="/jobs"', self.client.get("/jobs").text)
        client, _ = self.sign_in("petrov")
        self.assertNotIn('action="/jobs"', client.get("/jobs").text)

    def test_a_forged_form_is_refused(self):
        self.assertEqual(self.post(csrf="not-the-token", kind="dedup").status_code, 403)
        self.assertEqual(store.count(self.db), 0)

    def test_an_unknown_kind_is_refused(self):
        response = self.post(kind="rm -rf")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(store.count(self.db), 0)

    def test_a_group_without_prepared_rows_is_refused(self):
        # The form offers a list; a request that never met the form has to
        # meet the same list. Publishing an empty group takes the graph
        # lock to load nothing.
        self.assertIn("нет подготовленных строк",
                      self.refused(kind="publish", group="2025"))
        self.assertEqual(store.count(self.db), 0)

    def test_a_group_name_that_could_not_exist_is_refused(self):
        self.refused(kind="publish", group="../etc")
        self.assertEqual(store.count(self.db), 0)

    def test_the_group_offered_is_one_that_has_rows(self):
        self.assertIn(">2024</option>", self.client.get("/jobs").text)

    def test_collecting_one_work(self):
        self.assertEqual(self.post(kind="collect", work_id="W123").status_code, 303)
        self.assertEqual(store.recent(self.db)[0].payload["work_id"], "W123")

    def test_collecting_a_period(self):
        self.post(kind="collect", date_from="2024-01-01", date_to="2024-12-31")
        self.assertEqual(store.recent(self.db)[0].payload["date_to"], "2024-12-31")

    def test_the_group_of_a_collection_run_is_derived_not_typed(self):
        # group_name is what `pauk run` uses; a second naming rule here
        # would drift from it.
        self.post(kind="collect", work_id="W123")
        group = store.recent(self.db)[0].payload["group"]
        self.assertEqual(group, group_name(work_id="W123"))

    def test_a_collection_run_holds_only_its_group(self):
        self.post(kind="collect", work_id="W123")
        self.assertTrue(store.recent(self.db)[0].resource.startswith("group:"))

    def test_both_a_work_and_a_period_is_refused(self):
        self.assertIn("не оба сразу", self.refused(
            kind="collect", work_id="W1", date_from="2024-01-01", date_to="2024-02-01"))

    def test_an_empty_form_says_what_to_fill_in(self):
        # The commonest mistake: press the button without touching the
        # dates. The form must survive it.
        self.assertIn("укажите период", self.refused(kind="collect"))

    def test_the_complaint_is_shown_on_the_page_it_returns_to(self):
        # Carrying it in the address is only half: the page has to render it.
        location = self.post(kind="collect").headers["location"]
        self.assertIn("укажите период", self.client.get(location).text)

    def test_one_date_of_two_says_which_is_missing(self):
        # Told apart from an empty form: "choose a period" is unhelpful when
        # half of one is already typed.
        self.assertIn("вторая пустая", self.refused(kind="collect", date_from="2024-01-01"))

    def test_a_period_the_wrong_way_round_is_refused(self):
        self.assertIn("позже", self.refused(
            kind="collect", date_from="2024-12-31", date_to="2024-01-01"))

    def test_something_that_is_not_a_date_says_so(self):
        # Told apart from the wrong order: one message for both would be
        # wrong half the time.
        self.assertIn("не дата", self.refused(
            kind="collect", date_from="вчера", date_to="2024-01-01"))

    def test_rebuilding_the_map(self):
        self.post(kind="map", seed="7")
        payload = store.recent(self.db)[0].payload
        self.assertEqual(payload, {"seed": 7})

    def test_deduplicating_takes_no_arguments(self):
        self.assertEqual(self.post(kind="dedup").status_code, 303)
        self.assertEqual(store.recent(self.db)[0].payload, {})

    def test_the_page_can_point_at_what_was_just_queued(self):
        response = self.post(kind="dedup")
        self.assertIn("queued=", response.headers["location"])
        self.assertEqual(self.client.get(response.headers["location"]).status_code, 200)

    def test_nothing_is_started_by_the_request_itself(self):
        # The whole point of the queue: the request writes a document and
        # returns, and the worker does the rest.
        self.post(kind="publish", group="2024")
        self.assertEqual(store.recent(self.db)[0].state, JobState.QUEUED)


class CancelTest(unittest.TestCase):
    """Stopping a run that should not have been started."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        create_user(self.db, "petrov", "hunter2", role="editor")
        self.app = build(Settings(), self.db)
        self.app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client, self.csrf = self.sign_in("chief")

    def sign_in(self, login):
        client = TestClient(self.app, follow_redirects=False)
        client.post("/login", data={"login": login, "password": "hunter2"})
        csrf = self.db[SESSIONS].find_one({"_id": session_key(client.cookies[COOKIE])})["csrf"]
        return client, csrf

    def queued(self):
        return store.enqueue(self.db, JobKind.DEDUP, {}, actor="user:chief")

    def running(self):
        job = store.enqueue(self.db, JobKind.MAP, {}, actor="user:chief")
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        return job

    def cancel(self, job_id, client=None, csrf=None):
        client = client or self.client
        return client.post("/jobs/cancel",
                           data={"csrf": csrf or self.csrf, "job_id": job_id})

    def test_a_waiting_job_is_cancelled_outright(self):
        job = self.queued()
        self.assertEqual(self.cancel(job.id).status_code, 303)
        self.assertEqual(store.read(self.db, job.id).state, JobState.CANCELLED)

    def test_a_running_job_is_only_asked(self):
        # The worker looks at the request between steps, so a half-written
        # batch is never abandoned.
        job = self.running()
        self.cancel(job.id)
        stored = store.read(self.db, job.id)
        self.assertEqual(stored.state, JobState.RUNNING)
        self.assertTrue(stored.cancel_requested)

    def test_a_finished_job_cannot_be_cancelled(self):
        job = self.queued()
        store.finish(self.db, job.id, {})
        self.assertEqual(self.cancel(job.id).status_code, 404)

    def test_a_job_that_does_not_exist(self):
        self.assertEqual(self.cancel("no-such-job").status_code, 404)

    def test_an_editor_may_not_cancel(self):
        job = self.queued()
        client, csrf = self.sign_in("petrov")
        self.assertEqual(self.cancel(job.id, client, csrf).status_code, 403)
        self.assertEqual(store.read(self.db, job.id).state, JobState.QUEUED)

    def test_a_forged_form_is_refused(self):
        job = self.queued()
        self.assertEqual(self.cancel(job.id, csrf="not-the-token").status_code, 403)

    def offered(self, action):
        """Job ids the page offers a given button for.

        Read per form, not off the whole page: several buttons carry a job_id, and looking for the id
        alone finds any of them.
        """
        body = self.client.get("/jobs").text
        return re.findall(
            r'action="' + action + r'".*?name="job_id" value="([^"]+)"',
            body, re.S)

    def test_the_button_is_offered_while_a_job_can_still_be_stopped(self):
        waiting, live = self.queued(), self.running()
        offered = self.offered("/jobs/cancel")
        self.assertIn(waiting.id, offered)
        self.assertIn(live.id, offered)

    def test_no_cancel_button_once_the_job_is_over(self):
        job = self.queued()
        store.finish(self.db, job.id, {})
        self.assertNotIn(job.id, self.offered("/jobs/cancel"))

    def test_no_button_once_it_has_been_asked(self):
        job = self.running()
        self.cancel(job.id)
        page = self.client.get("/jobs").text
        self.assertNotIn(job.id, re.findall(r'name="job_id" value="([^"]+)"', page))
        self.assertIn("просили остановить", page)

    def test_an_editor_is_offered_no_buttons(self):
        self.queued()
        client, _ = self.sign_in("petrov")
        self.assertNotIn("/jobs/cancel", client.get("/jobs").text)


class DedupConfirmationTest(unittest.TestCase):
    """The merge cannot be undone, so it asks first, like deleting a node."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})

    def test_the_form_asks_before_submitting(self):
        page = self.client.get("/jobs").text
        self.assertIn("dedup-form", page)
        self.assertIn("confirm(", page[page.index("dedup-form"):])

    def test_the_question_says_it_cannot_be_undone(self):
        page = self.client.get("/jobs").text
        question = re.search(r'confirm\("([^"]+)"', page[page.index("dedup-form"):]).group(1)
        self.assertIn("необратим", question)

    def test_the_run_that_removes_things_asks_too(self):
        page = self.client.get("/jobs").text
        question = re.search(r'confirm\("([^"]+)"', page[page.index("prune-form"):]).group(1)
        self.assertIn("без галочки", question)

    def test_and_only_those_two(self):
        # Collecting, publishing and rebuilding the map ask nothing: run any
        # of them again and the result is the same. The two that take
        # something away are the two that stop and ask.
        self.assertEqual(self.client.get("/jobs").text.count("confirm("), 2)

    def test_counting_is_not_guarded(self):
        # The checkbox is what turns the run into one that removes, and the
        # question only comes up when it is ticked.
        page = self.client.get("/jobs").text
        script = page[page.index("prune-form"):]
        self.assertIn("form.apply.checked", script)


class PipelineOrderTest(unittest.TestCase):
    """The four buttons are not four equal choices.

    Three of them are a sequence - nothing reaches the graph until it is
    published, and nothing reaches the map until it is rebuilt - and the
    page has to say so, or a person picks one at random.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.db.publications.insert_one({"id": "W1", "groups": ["2026-08-30__W1"]})
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})

    def page(self):
        return self.client.get("/jobs").text

    def steps(self):
        return re.findall(
            r'<span class="num">(\d)</span>\s*<div class="body">\s*'
            r'<div class="head">\s*<b>([^<]+)</b>', self.page(), re.S)

    def test_the_pipeline_is_numbered_in_order(self):
        self.assertEqual([number for number, _ in self.steps()], ["1", "2", "3"])

    def test_collecting_comes_before_publishing(self):
        names = [name for _, name in self.steps()]
        self.assertLess(names.index("Собрать публикации"),
                        names.index("Выложить группу в граф"))

    def test_the_map_comes_last(self):
        self.assertEqual(self.steps()[-1][1], "Пересобрать карту")

    def test_deduplication_is_not_one_of_the_steps(self):
        # It is run when it is needed, not after every collection.
        self.assertNotIn("Дедупликация", [name for _, name in self.steps()])
        self.assertIn('class="card aside"', self.page())

    def test_the_stages_are_read_off_the_pipeline(self):
        # Written out here, the page would describe an older pipeline the
        # day somebody adds a stage.
        from pauk.pipeline.stages import ALL_STAGES
        page = self.page()
        for stage in ALL_STAGES:
            with self.subTest(stage=stage.name):
                self.assertIn(stage.name, page)

    def test_a_finished_run_is_dated_beside_its_step(self):
        job = store.enqueue(self.db, JobKind.PUBLISH, {"group": "2026-08-30__W1"})
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        store.finish(self.db, job.id, {})
        self.assertIn('class="ago"', self.page())

    def test_nothing_is_dated_before_the_first_run(self):
        self.assertNotIn('class="ago"', self.page())

    def test_the_three_areas_are_told_apart(self):
        job = store.enqueue(self.db, JobKind.MAP, {})
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        page = self.page()
        for marker in ('class="card flow"', 'class="card live"', "История"):
            with self.subTest(marker=marker):
                self.assertIn(marker, page)

    def test_the_cards_are_not_glued_together(self):
        # Three cards run one after another and need a gap between them.
        from pathlib import Path
        css = Path("pauk/admin/static/panel.css").read_text(encoding="utf-8")
        self.assertIn(".card + .card", css)
        # `.card + .card` stops at the folded block: <details> is not a
        # card, so the last card inside it would touch what comes next.
        self.assertIn(".steps { margin-top: 6px; margin-bottom: 22px; }", css)

    def test_the_fold_is_named_for_more_than_one_step(self):
        self.assertIn("Запустить шаги по отдельности", self.page())

    def test_the_whole_pipeline_is_offered_first(self):
        # The ordinary day is one button. Three forms with their
        # explanations are for when something is being redone by hand.
        page = self.page()
        self.assertLess(page.index("Запустить конвейер"),
                        page.index("Запустить шаги по отдельности"))

    def test_the_separate_steps_start_folded_away(self):
        page = self.page()
        self.assertIn("<details", page)
        # <details> rather than a script of our own: it works from the
        # keyboard and without JS.
        self.assertNotIn("<details open", page)

    def test_the_pipeline_can_be_queued(self):
        response = self.client.post("/jobs", data={
            "csrf": self.db[SESSIONS].find_one(
                {"_id": session_key(self.client.cookies[COOKIE])})["csrf"],
            "kind": "pipeline", "work_id": "W123", "seed": "42"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.recent(self.db)[0].kind, JobKind.PIPELINE)

    def test_the_two_deduplications_are_told_apart(self):
        # `dedup` is one of the ten enrichment stages *and* a button. The
        # stage sees one group, the button sees the whole graph, and a page
        # that does not say so reads as the same thing offered twice.
        page = self.page()
        self.assertIn("только внутри", page)
        self.assertIn("между разными группами", page)


class MapOptionsTest(unittest.TestCase):
    """The seed and the flag are checked by the payload model, not converted
    by hand: `int("null")` raises ValueError, and nothing above the route
    turns that into an answer, so the request would end in a 500."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def post(self, **data):
        return self.client.post("/jobs", data={"csrf": self.csrf, **data})

    def refused(self, **data):
        """The complaint the form comes back with, rather than a 500."""
        response = self.post(**data)
        self.assertEqual(response.status_code, 303)
        self.assertIn("problem=", response.headers["location"])
        return response

    def test_a_seed_that_is_not_a_number_is_refused_not_crashed(self):
        for value in ("null", "1e999", "NaN", "{}", "3.5", "0x10"):
            with self.subTest(seed=value):
                self.refused(kind="map", seed=value)
                self.assertEqual(store.count(self.db), 0)

    def test_the_same_holds_for_the_whole_pipeline(self):
        self.refused(kind="pipeline", work_id="W1", seed="null")
        self.assertEqual(store.count(self.db), 0)

    def test_a_missing_seed_falls_back_to_the_default(self):
        self.assertEqual(self.post(kind="map").status_code, 303)
        self.assertEqual(store.recent(self.db)[0].payload["seed"], 42)

    def test_a_real_seed_is_kept(self):
        self.post(kind="map", seed="7")
        self.assertEqual(store.recent(self.db)[0].payload["seed"], 7)


class SilentJobOnThePageTest(unittest.TestCase):
    """A run whose worker went away, seen from the panel.

    Clearing it needs a worker. With none running the page has to say so on its own, or the row sits
    under "under way" claiming to be in progress for ever.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})
        self.job = store.enqueue(self.db, JobKind.PUBLISH, {"group": "g"})
        store.claim(self.db, "worker-1")
        store.start(self.db, self.job.id)

    def page(self):
        return self.client.get("/jobs").text

    def go_quiet(self, minutes=20):
        from datetime import timedelta

        from pauk.jobs.models import now
        self.db[store.COLLECTION].update_one(
            {"_id": self.job.id},
            {"$set": {"heartbeat_at": now() - timedelta(minutes=minutes)}})

    def test_a_running_job_is_not_marked(self):
        self.assertNotIn("не отвечает", self.page())

    def test_a_silent_job_is_marked(self):
        self.go_quiet()
        self.assertIn("не отвечает", self.page())

    def test_it_is_marked_even_after_somebody_asked_it_to_stop(self):
        # Cancelled, and then sitting there saying it had been asked to
        # stop, with nothing ever moving it on.
        store.request_cancel(self.db, self.job.id)
        self.go_quiet()
        self.assertIn("не отвечает", self.page())

    def test_a_worker_coming_back_clears_it(self):
        store.request_cancel(self.db, self.job.id)
        self.go_quiet()
        store.reap_stale(self.db)
        self.assertEqual(store.read(self.db, self.job.id).state, JobState.CANCELLED)
        self.assertNotIn("Сейчас идёт", self.page())



class GiveUpTest(unittest.TestCase):
    """Closing a run nothing is performing any more.

    The worker settles abandoned jobs on its own, but only a running worker
    does, and only after the lock lease has run out. A job cancelled before
    it ever started holds nothing and is doing nothing; leaving it in "under
    way" for a quarter of an hour tells everybody a lie.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        create_user(self.db, "petrov", "hunter2", role="editor")
        self.app = build(Settings(), self.db)
        self.app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client, self.csrf = CancelTest.sign_in(self, "chief")

    def abandoned(self, *, quiet_minutes=20, cancelled=True):
        """A job a worker took and never came back from."""
        job = store.enqueue(self.db, JobKind.PIPELINE, {"group": "2024"}, actor="user:chief")
        store.claim(self.db, "worker-that-died")
        if cancelled:
            store.request_cancel(self.db, job.id)
        self.db[store.COLLECTION].update_one(
            {"_id": job.id},
            {"$set": {"heartbeat_at": now() - timedelta(minutes=quiet_minutes)}})
        return job

    def give_up(self, job_id, client=None, csrf=None):
        client = client or self.client
        return client.post("/jobs/give-up",
                           data={"csrf": csrf or self.csrf, "job_id": job_id})

    def test_a_cancelled_job_nobody_runs_is_closed_at_once(self):
        job = self.abandoned()
        self.assertEqual(self.give_up(job.id).status_code, 303)
        self.assertEqual(store.read(self.db, job.id).state, JobState.CANCELLED)

    def test_one_that_simply_died_is_recorded_as_failed(self):
        job = self.abandoned(cancelled=False)
        self.give_up(job.id)
        settled = store.read(self.db, job.id)
        self.assertEqual(settled.state, JobState.FAILED)
        self.assertIn("воркер", settled.error)

    def test_a_job_still_reporting_in_is_left_alone(self):
        # Two minutes of silence is a slow step, not a dead worker.
        job = self.abandoned(quiet_minutes=2)
        self.assertEqual(self.give_up(job.id).status_code, 409)
        self.assertEqual(store.read(self.db, job.id).state, JobState.CLAIMED)

    def test_a_job_whose_resource_is_held_is_left_alone(self):
        # Somebody is writing the graph. Silence there means a busy run, not
        # an absent one, and closing it would free a resource still in use.
        job = self.abandoned()
        with locks.held(self.db, job.resource, "somebody-else"):
            self.assertEqual(self.give_up(job.id).status_code, 409)
        self.assertEqual(store.read(self.db, job.id).state, JobState.CLAIMED)

    def test_a_finished_job_cannot_be_closed_again(self):
        job = self.abandoned()
        self.give_up(job.id)
        self.assertEqual(self.give_up(job.id).status_code, 409)

    def test_an_editor_may_not_close_one(self):
        job = self.abandoned()
        client, csrf = CancelTest.sign_in(self, "petrov")
        self.assertEqual(self.give_up(job.id, client, csrf).status_code, 403)
        self.assertEqual(store.read(self.db, job.id).state, JobState.CLAIMED)

    def test_the_button_shows_up_only_on_a_silent_job(self):
        live = store.enqueue(self.db, JobKind.MAP, {}, actor="user:chief")
        store.claim(self.db, "worker-1")
        store.start(self.db, live.id)
        dead = self.abandoned()
        offered = CancelTest.offered(self, "/jobs/give-up")
        self.assertIn(dead.id, offered)
        self.assertNotIn(live.id, offered)


class RepeatTest(unittest.TestCase):
    """Putting a finished run back in the queue from what it recorded."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        create_user(self.db, "petrov", "hunter2", role="editor")
        self.app = build(Settings(), self.db)
        self.app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client, self.csrf = CancelTest.sign_in(self, "chief")

    def failed(self):
        job = store.enqueue(self.db, JobKind.COLLECT,
                            {"group": "2026-03-01__to__2026-08-29",
                             "date_from": "2026-03-01", "date_to": "2026-08-29"},
                            actor="user:chief")
        store.claim(self.db, "worker-1")
        store.start(self.db, job.id)
        store.fail(self.db, job.id, "OpenAlex timed out")
        return job

    def repeat(self, job_id, client=None, csrf=None):
        client = client or self.client
        return client.post("/jobs/repeat",
                           data={"csrf": csrf or self.csrf, "job_id": job_id})

    def test_the_dates_come_back_without_being_typed_again(self):
        # Which is where a period gets mistyped and the run collects the
        # wrong months.
        job = self.failed()
        self.assertEqual(self.repeat(job.id).status_code, 303)
        again = store.recent(self.db)[0]
        self.assertEqual(again.payload, job.payload)
        self.assertEqual(again.kind, job.kind)
        self.assertEqual(again.state, JobState.QUEUED)

    def test_the_failure_stays_in_the_history(self):
        # Two attempts should read as two attempts.
        job = self.failed()
        self.repeat(job.id)
        self.assertEqual(store.count(self.db), 2)
        self.assertEqual(store.read(self.db, job.id).state, JobState.FAILED)

    def test_who_asked_for_the_rerun_is_recorded(self):
        job = self.failed()
        self.repeat(job.id)
        self.assertEqual(store.recent(self.db)[0].actor, "user:chief")

    def test_a_run_still_going_cannot_be_repeated(self):
        job = store.enqueue(self.db, JobKind.DEDUP, {}, actor="user:chief")
        self.assertEqual(self.repeat(job.id).status_code, 404)
        self.assertEqual(store.count(self.db), 1)

    def test_an_editor_may_not_repeat_one(self):
        job = self.failed()
        client, csrf = CancelTest.sign_in(self, "petrov")
        self.assertEqual(self.repeat(job.id, client, csrf).status_code, 403)
        self.assertEqual(store.count(self.db), 1)

    def test_the_button_shows_up_on_what_has_ended(self):
        done = self.failed()
        waiting = store.enqueue(self.db, JobKind.DEDUP, {}, actor="user:chief")
        offered = CancelTest.offered(self, "/jobs/repeat")
        self.assertIn(done.id, offered)
        self.assertNotIn(waiting.id, offered)


class PhaseBarTest(unittest.TestCase):
    """Three segments for the three phases a pipeline run is made of."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        self.app = build(Settings(), self.db)
        self.app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client, self.csrf = CancelTest.sign_in(self, "chief")

    def under_way(self, kind, step, phase=None):
        job = store.enqueue(self.db, kind, {"group": "2024"} if kind is not JobKind.DEDUP else {},
                            actor="user:chief")
        store.claim(self.db, "w")
        store.start(self.db, job.id)
        store.progress(self.db, job.id, step, phase=phase)
        return job

    def segments(self):
        body = self.client.get("/jobs").text
        block = re.search(r'<div class="phases".*?</div>', body, re.S)
        return re.findall(r'<span class="([^"]*)">', block.group()) if block else []

    def test_the_phases_behind_it_are_filled(self):
        self.under_way(JobKind.PIPELINE, "выкладка в граф", phase=1)
        self.assertEqual(self.segments(), ["done", "now", ""])

    def test_the_first_phase_fills_nothing_yet(self):
        self.under_way(JobKind.PIPELINE, "persons", phase=0)
        self.assertEqual(self.segments(), ["now", "", ""])

    def test_the_last_one_leaves_none_empty(self):
        self.under_way(JobKind.PIPELINE, "пересборка карты", phase=2)
        self.assertEqual(self.segments(), ["done", "done", "now"])

    def test_a_single_step_gets_no_bar(self):
        # There is nothing to divide: it is one thing, not three.
        self.under_way(JobKind.MAP, "пересборка карты")
        self.assertEqual(self.segments(), [])

    def test_the_step_is_still_named_beside_it(self):
        # The bar answers "how much is left", the words answer "what now".
        self.under_way(JobKind.PIPELINE, "repositories", phase=0)
        self.assertIn("repositories", self.client.get("/jobs").text)


class PruneJobTest(unittest.TestCase):
    """Scheduling the comparison from the page instead of a terminal.

    Counting and removing are the same run with a different payload, so the
    page can offer the safe one by default and the other behind a tick.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one(
            {"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def queued(self):
        return store.read(self.db, list(self.db[store.COLLECTION].find())[0]["_id"])

    def test_the_page_offers_it(self):
        self.assertIn('value="prune"', self.client.get("/jobs").text)

    def test_an_unticked_box_queues_a_run_that_only_counts(self):
        response = self.client.post("/jobs", data={"csrf": self.csrf, "kind": "prune"})
        self.assertEqual(response.status_code, 303)
        job = self.queued()
        self.assertEqual(job.kind, JobKind.PRUNE)
        self.assertEqual(job.payload, {"apply": False})

    def test_a_ticked_box_queues_one_that_removes(self):
        self.client.post("/jobs", data={"csrf": self.csrf, "kind": "prune", "apply": "true"})
        self.assertEqual(self.queued().payload, {"apply": True})

    def test_it_waits_for_whatever_else_is_writing_the_graph(self):
        # It deletes nodes and edges, so it contends with a publish and a
        # dedup rather than running beside one.
        self.client.post("/jobs", data={"csrf": self.csrf, "kind": "prune"})
        self.assertEqual(self.queued().resource, "graph")

    def test_an_editor_cannot_queue_one(self):
        create_user(self.db, "petrov", "hunter2", role="editor")
        client = TestClient(build(Settings(), self.db), follow_redirects=False)
        client.post("/login", data={"login": "petrov", "password": "hunter2"})
        csrf = self.db[SESSIONS].find_one(
            {"_id": session_key(client.cookies[COOKIE])})["csrf"]
        response = client.post("/jobs", data={"csrf": csrf, "kind": "prune"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.db[store.COLLECTION].count_documents({}), 0)


class ResultTooLongTest(unittest.TestCase):
    """A full run hands back forty-odd counters.

    Down one table cell they push the neighbouring columns apart and bury
    every other run in the history under one of them.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "chief", "hunter2", role="admin")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: FakePanelGraph()
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "chief", "password": "hunter2"})

    def finished(self, kind, payload, result):
        job = store.enqueue(self.db, kind, payload, actor="user:roman")
        store.claim(self.db, "w1")
        store.start(self.db, job.id)
        store.finish(self.db, job.id, result)
        return job

    def test_a_short_result_is_read_without_clicking(self):
        self.finished(JobKind.PRUNE, {"apply": False},
                      {"prune_nodes": 1, "prune_relationships": 2, "prune_kept_by_hand": 3})
        body = self.client.get("/jobs").text
        self.assertIn("prune_kept_by_hand", body)
        self.assertNotIn("<details>", body.split("История")[-1])

    def test_a_long_one_is_folded_behind_how_many_there_are(self):
        many = {f"count_{index:02}": index for index in range(43)}
        self.finished(JobKind.PIPELINE, {"group": "g", "date_from": "2026-01-01"}, many)
        body = self.client.get("/jobs").text
        self.assertIn("итог: 43 показателя", body)
        # Folded, not dropped: the numbers are still there to open.
        self.assertIn("count_42", body)

    def test_the_line_between_is_still_open(self):
        # Twelve is the last size shown as it is; the threshold is a
        # decision, not a rounding.
        self.finished(JobKind.DEDUP, {}, {f"count_{index:02}": index for index in range(12)})
        self.assertNotIn("<summary", self.client.get("/jobs").text.split("История")[-1])
