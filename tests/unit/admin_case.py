import unittest

import mongomock
from fastapi.testclient import TestClient

from pauk.admin import deps
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
from pauk.settings import Settings
from tests.support.graph import FakePanelGraph


def build_panel(db):
    """Keep local Neo4j credentials and HTTPS-only cookies out of HTTP tests."""
    return build(Settings(neo4j_password="", admin_secure_cookie=False), db)


class AdminGraphTestCase(unittest.TestCase):
    """Admin screens sharing one in-memory graph across requests within a test."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()

    def make_client(self, *, raise_server_exceptions=True):
        app = build_panel(self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        client = TestClient(app, follow_redirects=False, raise_server_exceptions=raise_server_exceptions)
        self.addCleanup(client.close)
        return client

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        token = self.client.cookies[COOKIE]
        return self.db[SESSIONS].find_one({"_id": session_key(token)})["csrf"]
