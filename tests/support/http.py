import io
import json
from urllib.parse import urlsplit

import requests
from requests.adapters import BaseAdapter

# The benchmark suite patches Session.send. Only the guarded sessions below need the original.
_SESSION_SEND = requests.Session.send


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.extra_sleep = 0.0
        self.before_wait = None

    def __call__(self):
        return self.now

    def wait(self, timeout=None):
        if timeout is None:
            raise AssertionError("a concurrency slot leaked")
        if self.before_wait is not None:
            callback, self.before_wait = self.before_wait, None
            callback()
        self.now += timeout + self.extra_sleep
        self.extra_sleep = 0.0


class JsonAdapter(BaseAdapter):
    def __init__(self, handler):
        self.handler = handler

    def send(self, request, **kwargs):
        status, headers, payload = self.handler(request)
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response.url = request.url
        response.request = request
        response._content = json.dumps(payload).encode()
        response.raw = io.BytesIO(response._content)
        return response

    def close(self):
        pass


class _TransportSession(requests.Session):
    def send(self, request, **kwargs):
        if not isinstance(self.get_adapter(request.url), JsonAdapter):
            raise AssertionError("test attempted to use a real HTTP adapter")
        return _SESSION_SEND(self, request, **kwargs)


def attach_transport(client, handler):
    session = _TransportSession()
    session.headers.update(client.session.headers)
    client.session.close()
    client.session = session
    session.mount("https://", JsonAdapter(handler))
    return client


class LocalSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False

    def send(self, request, **kwargs):
        if urlsplit(request.url).hostname not in {"127.0.0.1", "localhost"}:
            raise AssertionError("test attempted an external HTTP request")
        return _SESSION_SEND(self, request, **kwargs)
