import gzip
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from heapq import heappush
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import mongomock
import pymupdf
import requests
from pymongo.errors import AutoReconnect

from pauk.ingest.aggregate import build_publication
from pauk.models import CodeLink, LinkOccurrence, Publication, PublicationSourceRecord, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.publication import ArxivSource
from pauk.pipeline.stages.code_links import CodeLinksStage, _extract_pdf, _PdfRequest, _PdfResult
from pauk.settings import Settings
from pauk.sources.base import DownloadState, HttpClient, HttpRequestError
from pauk.sources.pdf import PdfDownloader
from pauk.sources.rate_limit import HostRateLimiter, RateLimit, RequestDeferred
from pauk.storage import PdfStore, PreparedStore, RawStore
from pauk.storage.atomic import atomic_write_bytes
from pauk.storage.pdf import pdf_inputs_key
from tests.unit.test_rate_limit import _Clock

_SEND = requests.Session.send


class _LocalSession(requests.Session):
    def send(self, request, **kwargs):
        # Benchmark fixtures replace Session.send; this bypass permits only our local server.
        if urlsplit(request.url).hostname not in {"127.0.0.1", "localhost"}:
            raise AssertionError("test attempted an external HTTP request")
        return _SEND(self, request, **kwargs)


def _client(*args, **kwargs):
    client = HttpClient(*args, **kwargs)
    client.session.close()
    client.session = _LocalSession()
    return client


def _pdf(repo="repo"):
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), f"Code: https://github.com/org/{repo}")
        return document.tobytes()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def handle(self):
        with suppress(ConnectionResetError, ConnectionAbortedError):
            super().handle()

    def do_GET(self):
        host = urlsplit("http://" + self.headers["Host"]).hostname
        path = urlsplit(self.path).path
        with self.server.lock:
            self.server.active[host] += 1
            self.server.peak[host] = max(self.server.peak[host], self.server.active[host])
            self.server.counts[path] += 1
            count = self.server.counts[path]
        try:
            self.respond(path, count)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            self.close_connection = True
        finally:
            with self.server.lock:
                self.server.active[host] -= 1

    def respond(self, path, count):
        query = parse_qs(urlsplit(self.path).query)
        if path == "/headers-drip":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Drip: ")
            for _ in range(30):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.035)
            self.wfile.write(b"\r\nContent-Length: 0\r\n\r\n")
            return
        if path == "/headers":
            time.sleep(float(query.get("delay", [0.4])[0]))
        if path == "/redirect-slow":
            time.sleep(float(query.get("delay", [0.1])[0]))
        if path == "/after-cache":
            self.server.held.wait(2)
        body = self.server.pdf
        status = 200
        headers = {}
        if path == "/html":
            body = b"<html>not a PDF</html>"
        elif path == "/refused":
            status = 403
        elif (path == "/flaky" and count == 1) or path == "/unreachable":
            status = 503
        elif path == "/pause":
            status = 429
            headers["Retry-After"] = "3600"
        elif path == "/pause-once" and count == 1:
            status = 429
            headers["Retry-After"] = "1"
        elif path == "/limited":
            headers.update({"X-Concurrency-Limit": "1", "X-Rate-Limit-Limit": "2", "X-Rate-Limit-Interval": "1s"})
        elif path in {"/redirect", "/redirect-drip", "/redirect-slow"}:
            status = 302
            body = b"redirect"
            headers["Location"] = query.get("to", ["/pdf"])[0]
        elif path == "/loop":
            status = 302
            body = b""
            headers["Location"] = "/loop"
        chunked = path.startswith("/chunked")
        if path == "/chunked-gzip":
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if path == "/html" else "application/pdf")
        self.send_header("Transfer-Encoding" if chunked else "Content-Length", "chunked" if chunked else str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        if query.get("close"):
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.flush()
        if path in {"/held", "/held-second-source"} or (path == "/api/download" and query.get("url") == ["https://doi.org/10.1/held"]):
            self.server.held.set()
            self.server.release.wait(2)
        if path == "/stall":
            time.sleep(0.4)
        if path == "/drop" and count == 1:
            self.wfile.write(body[:12])
            self.wfile.flush()
            self.close_connection = True
            return
        if chunked:
            for part in (body[:23], body[23:]):
                self.wfile.write(f"{len(part):X}\r\n".encode())
                if path == "/chunked-drop" and count == 1:
                    self.wfile.write(part[:3])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        elif path in {"/drip", "/redirect-drip"}:
            for byte in body:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.02)
        else:
            self.wfile.write(body)
        self.wfile.flush()


class LocalPdfTest(unittest.TestCase):
    secure = False

    @classmethod
    def setUpClass(cls):
        if cls.secure and shutil.which("openssl") is None:
            raise unittest.SkipTest("openssl is needed for the local HTTPS fixture")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        cls.server.lock = threading.Lock()
        cls.server.active, cls.server.peak, cls.server.counts = Counter(), Counter(), Counter()
        cls.server.held, cls.server.release = threading.Event(), threading.Event()
        cls.server.pdf = _pdf()
        if cls.secure:
            temporary = tempfile.TemporaryDirectory()
            cls.addClassCleanup(temporary.cleanup)
            root = Path(temporary.name)
            config = root / "cert.cnf"
            config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                              "[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n")
            cls.cert = root / "cert.pem"
            key = root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-keyout", str(key), "-out", str(cls.cert), "-config", str(config)],
                           check=True, capture_output=True)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cls.cert, key)
            cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"{'https' if cls.secure else 'http'}://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        # The fixture only listens on IPv4. Avoid waiting for an IPv6 refusal on localhost.
        self.enterContext(patch("urllib3.util.connection.HAS_IPV6", False))
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}))
        self.enterContext(patch("pauk.sources.base.RATE_LIMITER", HostRateLimiter()))
        self.enterContext(patch("pauk.sources.pdf.PDF_RATE_LIMITER", HostRateLimiter()))
        with self.server.lock:
            self.server.counts.clear()
            self.server.peak.clear()
        self.server.held.clear()
        self.server.release.clear()
        self.addCleanup(self.server.release.set)
        self.client = _client(0.2, default_rate_limit=RateLimit(max_concurrent=2))
        if self.secure:
            self.client.session.verify = str(self.cert)
        self.addCleanup(self.client.close)

    def fetch(self, path, **kwargs):
        return self.client.get_bytes(self.url + path, retries=kwargs.pop("retries", 0),
                                     deadline=kwargs.pop("deadline", 0.5), **kwargs)


class PdfTransportTest(LocalPdfTest):
    def test_deferred_api_admission_does_not_reserve_a_pdf_start(self):
        path = "/pdf-deferred-admission"
        url = self.url + path
        clock = _Clock()
        host = urlsplit(self.url).hostname
        api = HostRateLimiter(clock=clock)
        pdf = HostRateLimiter(clock=clock)
        client = _client(0.2, rate_limiter=api, rate_limits={host: RateLimit(5)},
                         default_rate_limiter=pdf, default_rate_limit=RateLimit(10, 2))
        self.addCleanup(client.close)
        self.assertEqual(client.get_bytes(url, state=DownloadState()), self.server.pdf)
        clock.now += 0.15
        state = DownloadState()
        with self.assertRaises(RequestDeferred) as deferred:
            client.get_bytes(url, state=state)
        self.assertAlmostEqual(deferred.exception.ready_at, 100.2)
        self.assertEqual(self.server.counts[path], 1)
        clock.now = deferred.exception.ready_at
        self.assertEqual(client.get_bytes(url, state=state), self.server.pdf)
        self.assertEqual(self.server.counts[path], 2)

    def test_synchronous_download_deadline_also_starts_after_admission(self):
        limiter = self.client.rate_limiter
        with limiter.slot("127.0.0.1", RateLimit()):
            limiter.pause("127.0.0.1", 0.4)
        self.assertEqual(self.fetch("/pdf", deadline=0.2, max_wait=1), self.server.pdf)

    def test_pdf_concurrency_does_not_lower_an_api_profile_on_the_same_host(self):
        host = urlsplit(self.url).hostname
        pdf_limiter = HostRateLimiter(host_limits={host: RateLimit(10)})
        self.enterContext(patch("pauk.sources.pdf.PDF_RATE_LIMITER", pdf_limiter))
        profile = {host: RateLimit(100, 5)}
        api = _client(1, rate_limits=profile)
        self.addCleanup(api.close)
        api.get_bytes(self.url + "/pdf", retries=0)

        def factory(*args, **kwargs):
            return _client(*args, rate_limits=profile, **kwargs)

        downloader = PdfDownloader(Settings(pdf_host_concurrency=2, pdf_retries=0), client_factory=factory)
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                held = [pool.submit(downloader.get_bytes, self.url + "/held") for _ in range(2)]
                try:
                    until = time.monotonic() + 1
                    while self.server.counts["/held"] < 2 and time.monotonic() < until:
                        time.sleep(0.005)
                    self.assertEqual(self.server.counts["/held"], 2)
                    ordinary = pool.submit(api.get_bytes, self.url + "/pdf", retries=0)
                    self.assertEqual(ordinary.result(timeout=0.4), self.server.pdf)
                finally:
                    self.server.release.set()
                self.assertTrue(all(future.result(timeout=1) == self.server.pdf for future in held))
        finally:
            downloader.close()
        self.assertEqual(api.rate_limiter._hosts[host].limit, RateLimit(100, 5))
        self.assertEqual(pdf_limiter._hosts[host].limit, RateLimit(10))

    def test_pdf_server_headers_apply_to_a_later_api_client(self):
        downloader = PdfDownloader(Settings(pdf_retries=0), client_factory=_client)
        self.addCleanup(downloader.close)
        self.assertEqual(downloader.get_bytes(self.url + "/limited"), self.server.pdf)
        downloader.close()
        host = urlsplit(self.url).hostname
        api = _client(1, rate_limits={host: RateLimit(100, 5)})
        self.addCleanup(api.close)
        api.get_bytes(self.url + "/pdf", retries=0)
        self.assertEqual(api.rate_limiter._hosts[host].limit, RateLimit(2, 1))

    def test_downloaders_share_the_strictest_active_host_cap(self):
        strict = PdfDownloader(Settings(pdf_host_concurrency=1, pdf_retries=0), client_factory=_client)
        relaxed = PdfDownloader(Settings(pdf_host_concurrency=2, pdf_retries=0), client_factory=_client)
        self.addCleanup(strict.close)
        self.addCleanup(relaxed.close)
        self.assertEqual(strict.get_bytes(self.url + "/pdf"), self.server.pdf)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(relaxed.get_bytes, self.url + "/held")
            try:
                self.assertTrue(self.server.held.wait(1))
                with self.assertRaises(RequestDeferred):
                    relaxed.get_bytes(self.url + "/pdf", state=DownloadState())
                self.assertEqual(self.server.counts["/pdf"], 1)
                strict.close()
                second = pool.submit(relaxed.get_bytes, self.url + "/held")
                until = time.monotonic() + 1
                while self.server.counts["/held"] < 2 and time.monotonic() < until:
                    time.sleep(0.005)
                self.assertEqual(self.server.counts["/held"], 2)
                with self.assertRaises(RequestDeferred):
                    relaxed.get_bytes(self.url + "/pdf", state=DownloadState())
            finally:
                self.server.release.set()
            self.assertEqual(first.result(timeout=1), self.server.pdf)
            self.assertEqual(second.result(timeout=1), self.server.pdf)

    def test_pdf_responses_keep_server_pauses_shared_with_api_clients(self):
        host = urlsplit(self.url).hostname
        profile = {host: RateLimit(100, 5)}
        api = _client(1, rate_limits=profile)
        self.addCleanup(api.close)
        api.get_bytes(self.url + "/pdf", retries=0)

        def factory(*args, **kwargs):
            return _client(*args, rate_limits=profile, **kwargs)

        downloader = PdfDownloader(Settings(pdf_retries=0, pdf_max_retry_wait=0), client_factory=factory)
        self.addCleanup(downloader.close)
        with self.assertRaises(HttpRequestError):
            downloader.get_bytes(self.url + "/pause")
        self.assertGreater(api.rate_limiter._hosts[host].paused_until, time.monotonic() + 3590)

    def test_retry_count_is_applied_per_pdf_without_changing_generic_api_defaults(self):
        for retries in (0, 1, 2, 3):
            with self.subTest(retries=retries), patch("pauk.sources.base.HttpClient._backoff_delay", return_value=0):
                before = self.server.counts["/unreachable"]
                downloader = PdfDownloader(Settings(pdf_retries=retries), client_factory=_client)
                try:
                    with self.assertRaises(HttpRequestError):
                        downloader.get_bytes(self.url + "/unreachable")
                    self.assertEqual(self.server.counts["/unreachable"] - before, retries + 1)
                finally:
                    downloader.close()

    def test_normal_chunked_and_gzip_bodies_are_complete(self):
        for path in ("/pdf", "/chunked", "/chunked-gzip"):
            with self.subTest(path=path):
                self.assertEqual(self.fetch(path), self.server.pdf)
        self.assertFalse(self.client._active_reads)

    def test_header_status_and_partial_body_failures_retry_the_entire_request(self):
        for path in ("/flaky", "/drop", "/chunked-drop"):
            with self.subTest(path=path), patch("pauk.sources.base.HttpClient._backoff_delay", return_value=0):
                self.assertEqual(self.fetch(path, retries=1), self.server.pdf)
                self.assertEqual(self.server.counts[path], 2)

    def test_403_is_not_retried(self):
        with self.assertRaises(HttpRequestError) as context:
            self.fetch("/refused", retries=3)
        self.assertEqual(context.exception.status_code, 403)
        self.assertEqual(self.server.counts["/refused"], 1)

    def test_deadline_covers_headers_body_and_redirect_body(self):
        for path in ("/headers", "/headers-drip", "/drip", "/drip?close=1", "/redirect-drip"):
            with self.subTest(path=path):
                started = time.monotonic()
                with self.assertRaises(HttpRequestError):
                    self.fetch(path, timeout=1, deadline=0.15)
                self.assertLess(time.monotonic() - started, 0.65)
                self.assertFalse(self.client._active_reads)
                self.assertEqual(self.fetch("/pdf"), self.server.pdf)

    def test_read_timeout_is_independent_of_the_whole_attempt_budget(self):
        started = time.monotonic()
        with self.assertRaises(HttpRequestError):
            self.fetch("/stall", timeout=(0.1, 0.06), deadline=1)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_zero_wait_budget_does_not_sleep_or_retry_after_a_network_timeout(self):
        with self.assertRaises(HttpRequestError):
            self.fetch("/stall", timeout=(0.1, 0.03), retries=3, max_wait=0)
        self.assertEqual(self.server.counts["/stall"], 1)

    def test_redirect_hops_share_one_deadline(self):
        target = quote(self.url + "/headers?delay=0.1", safe="")
        started = time.monotonic()
        with self.assertRaises(HttpRequestError):
            self.fetch("/redirect-slow?delay=0.1&to=" + target, deadline=0.15, timeout=1)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(self.client._active_reads)

    def test_redirects_are_bounded(self):
        with self.assertRaises(HttpRequestError):
            self.fetch("/loop", timeout=0.2, deadline=1)

    def test_streamed_download_returns_the_final_url_after_deferred_redirect(self):
        target = self.url.replace("127.0.0.1", "localhost") + "/pdf"
        source = self.url + "/redirect?to=" + quote(target, safe="")
        state = DownloadState()
        with self.client.rate_limiter.slot("localhost", RateLimit(max_concurrent=1)):
            with self.assertRaises(RequestDeferred):
                self.client.get_bytes_with_url(source, deadline=1, retries=0, state=state)
            end = state.deadline
            self.assertIsNotNone(end)
            with self.assertRaises(RequestDeferred) as deferred:
                self.client.get_bytes_with_url(source, deadline=1, retries=0, state=state)
            self.assertEqual(deferred.exception.host, "localhost")
            self.assertEqual(state.deadline, end)
            self.assertEqual(state.attempt, 0)
            self.assertEqual(self.server.counts["/pdf"], 0)

        data, final_url = self.client.get_bytes_with_url(source, deadline=1, retries=0, state=state)

        self.assertEqual(data, self.server.pdf)
        self.assertEqual(final_url, target)
        self.assertEqual(self.server.counts["/redirect"], 1)

    def test_redirect_keeps_its_cookies_when_another_worker_resumes_it(self):
        other_host = self.url.replace("127.0.0.1", "localhost")
        respond = _Handler.respond

        def serve(handler, path, count):
            if path == "/final-pdf" and handler.headers.get("Cookie") == "download=expected":
                return respond(handler, path, count)
            status, cookie, location = {
                "/start": (302, "download=expected; Path=/", other_host + "/hop"),
                "/other-download": (200, "download=other; Path=/", None),
                "/hop": (302, None, self.url + "/final-pdf"),
                "/final-pdf": (403, None, None),
            }[path]
            handler.send_response(status)
            if cookie:
                handler.send_header("Set-Cookie", cookie)
            if location:
                handler.send_header("Location", location)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        downloader = PdfDownloader(Settings(pdf_host_concurrency=2, pdf_retries=0), client_factory=_client)
        self.addCleanup(downloader.close)
        state = DownloadState()
        start = self.url + "/start"
        with (ThreadPoolExecutor(1) as first_worker, ThreadPoolExecutor(1) as second_worker,
              patch.object(_Handler, "respond", serve)):
            second_worker.submit(downloader.get_bytes, self.url + "/other-download").result(timeout=2)
            with self.assertRaises(RequestDeferred):
                first_worker.submit(downloader.get_bytes, start, state=state).result(timeout=2)
            with self.assertRaises(RequestDeferred):
                second_worker.submit(downloader.get_bytes, start, state=state).result(timeout=2)
            result = first_worker.submit(downloader.get_bytes, start, state=state).result(timeout=2)

        self.assertEqual(result, self.server.pdf)

    def test_final_429_preserves_shared_pause_without_waiting_an_hour(self):
        with self.assertRaises(HttpRequestError):
            self.fetch("/pause", retries=0, max_wait=1)
        second = _client(0.1, default_rate_limit=RateLimit(max_concurrent=2))
        self.addCleanup(second.close)
        with self.assertRaisesRegex(HttpRequestError, "host paused"):
            second.get_bytes(self.url + "/pdf", retries=3, deadline=0.3, max_wait=1)
        self.assertEqual(self.server.counts["/pdf"], 0)

    def test_cancelling_a_slow_body_releases_the_worker_and_host_slot(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.fetch, "/drip", timeout=1, deadline=5)
            until = time.monotonic() + 1
            while not self.client._active_reads and time.monotonic() < until:
                time.sleep(0.005)
            self.assertTrue(self.client._active_reads)
            self.client.cancel()
            with self.assertRaises(CancelledError):
                future.result(timeout=1)
        self.assertFalse(self.client._active_reads)

    def test_redirect_target_concurrency_is_shared_between_clients(self):
        pdf_limiter = HostRateLimiter(host_limits={"localhost": RateLimit(20)})
        self.enterContext(patch("pauk.sources.pdf.PDF_RATE_LIMITER", pdf_limiter))
        config = Settings(pdf_host_concurrency=1, pdf_retries=0, pdf_read_timeout=1)
        downloader = PdfDownloader(config, client_factory=_client)
        self.addCleanup(downloader.close)
        target = f"http://localhost:{self.server.server_port}/headers?delay=0.06"
        urls = [target, self.url + "/redirect?to=" + target, target]
        with ThreadPoolExecutor(max_workers=3) as pool:
            result = list(pool.map(downloader.get_bytes, urls))
        self.assertTrue(all(data == self.server.pdf for data in result))
        self.assertEqual(self.server.peak["localhost"], 1)
        self.assertEqual(pdf_limiter._hosts["localhost"].limit, RateLimit(20))
        self.assertGreaterEqual(len(downloader._clients), 2)
        self.assertEqual(len({id(client.session) for client in downloader._clients}), len(downloader._clients))


class PdfStageTest(LocalPdfTest):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "test")
        self.raw = RawStore(self.db, "test")
        self.config = Settings(data_dir=Path(folder.name), pdf_read_timeout=0.5,
                               pdf_connect_timeout=0.2, pdf_download_deadline=1, pdf_retries=0)
        self.enterContext(patch("pauk.pipeline.stages.code_links.HttpClient", side_effect=_client))

    def test_host_pause_does_not_delay_cached_publications_from_the_same_host(self):
        self.prepared.write_models("publications", [
            Publication(id=key, title="paper", pdf_urls=[self.url + "/pdf"]) for key in ("W1", "W2")
        ])
        PdfStore(self.db, self.config.pdf_dir).save("W2", self.server.pdf)
        limiter = self.client.rate_limiter
        with limiter.slot("127.0.0.1", RateLimit()):
            limiter.pause("127.0.0.1", 1)

        def stop_after_cached(_label, done, _total):
            if done:
                raise CancelledError

        config = Settings(**(self.config.__dict__ | {"pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=stop_after_cached)
        stage.REPORT_SECONDS = 0
        with self.assertRaises(CancelledError):
            stage.run()
        rows = {publication.id: publication for publication in self.prepared.read_models("publications", Publication)}
        self.assertNotIn("code_links", rows["W1"].processing)
        self.assertEqual(rows["W2"].processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(self.server.counts["/pdf"], 0)

    def test_crawler_health_check_does_not_block_cached_publications(self):
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Needs crawler", doi="10.1/test"),
            Publication(id="W2", title="Cached"),
        ])
        PdfStore(self.db, self.config.pdf_dir).save("W2", self.server.pdf)
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": self.url + "/api"}))
        cached_saved = threading.Event()
        probe_results = []
        get_bytes = HttpClient.get_bytes

        def read(client, url, **kwargs):
            if url == config.pdf_crawler_url + "/health":
                probe_results.append(cached_saved.wait(timeout=2))
            return get_bytes(client, url, **kwargs)

        def progress(_label, done, _total):
            if done and any(pub.processing.get("code_links") for pub in
                            self.prepared.get_models("publications", ["W2"], Publication)):
                cached_saved.set()

        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with patch.object(HttpClient, "get_bytes", read):
            self.assertEqual(stage.run()["publications"], 2)

        self.assertEqual(probe_results, [True])
        self.assertEqual(self.server.counts, {"/api/health": 1, "/api/download": 1})

    def test_waiting_for_shared_crawler_check_does_not_block_another_host(self):
        crawler = self.url + "/api"
        other_url = "https://second.test/ready.pdf"
        records = [Publication(id=f"W{i:02}", title="Needs crawler", doi=f"10.1/test{i}")
                   for i in range(1, 13)]
        first = PublicationSourceRecord(source="openalex", source_id="W60", type="article",
                                        pdf_urls=[self.url + "/cached.pdf"])
        second = PublicationSourceRecord(source="openalex", source_id="W61", type="preprint", pdf_urls=[other_url])
        ready = build_publication("W60", [first, second])
        self.prepared.upsert_models("publications", [*records, ready])
        cache = PdfStore(self.db, self.config.pdf_dir)
        cache.save(first.key, _pdf("cached"))
        cache.save(second.key, b"corrupt PDF")
        other_started = threading.Event()
        probe_results = []

        def download(url):
            if url == crawler + "/health":
                probe_results.append(other_started.wait(timeout=2))
                return b"ok"
            if url == other_url:
                other_started.set()
            return _pdf("downloaded")

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 2,
                                                    "pdf_crawler_url": crawler}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        with self.stub_downloads(stage, download):
            self.assertEqual(stage.run()["publications"], len(records) + 1)

        self.assertEqual(probe_results, [True])

    @staticmethod
    def stub_downloads(stage, reader):
        perform = stage._perform_pdf_io

        def dispatch(task):
            if isinstance(task, _PdfRequest):
                return reader(task.url)
            return perform(task)

        return patch.object(stage, "_perform_pdf_io", side_effect=dispatch)

    def test_late_write_from_another_group_keeps_the_current_pdf(self):
        old_url = "https://first.test/old.pdf"
        new_url = "https://first.test/new.pdf"
        old_pdf, new_pdf = _pdf("old"), _pdf("new")
        old = Publication(id="W1", title="Paper", pdf_urls=[old_url])
        self.prepared.upsert_models("publications", [old])
        other = PreparedStore(self.db, "other")
        other.upsert_models("publications", [old])
        before_file, resume_old = threading.Event(), threading.Event()

        def file_write(path, data):
            if data == old_pdf:
                before_file.set()
                if not resume_old.wait(timeout=5):
                    raise AssertionError("new group did not finish")
            return write(path, data)

        write = atomic_write_bytes
        first = CodeLinksStage(self.prepared, self.raw, self.config)
        second = CodeLinksStage(other, RawStore(self.db, other.group), self.config)
        with (self.stub_downloads(first, lambda _: old_pdf),
              self.stub_downloads(second, lambda _: new_pdf),
              patch("pauk.storage.pdf.atomic_write_bytes", side_effect=file_write),
              ThreadPoolExecutor(1) as pool):
            future = pool.submit(first.run)
            try:
                self.assertTrue(before_file.wait(timeout=3))
                other.modify_model("publications", "W1", Publication,
                                   lambda pub: setattr(pub, "pdf_urls", [new_url]))
                self.assertEqual(second.run()["publications"], 1)
                cache = PdfStore(self.db, self.config.pdf_dir)
                self.assertEqual(cache.read("W1", inputs_key=pdf_inputs_key([new_url], None)), new_pdf)
            finally:
                resume_old.set()
            self.assertEqual(future.result(timeout=3)["publications"], 0)

        [pub] = other.read_models("publications", Publication)
        [links] = other.read_models("repo_links", RepoLink)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/new"])
        self.assertEqual(cache.read("W1", inputs_key=pdf_inputs_key([new_url], None)), new_pdf)
        self.assertEqual(second.run()["publications"], 0)

    def test_ctrl_c_during_mongo_write_keeps_another_publications_parsed_result(self):
        first = PublicationSourceRecord(source="openalex", source_id="W2", type="article",
                                        pdf_urls=["https://first.test/cached.pdf"])
        second = PublicationSourceRecord(source="openalex", source_id="W3", type="preprint",
                                         pdf_urls=["https://second.test/held.pdf"])
        ready = Publication(id="W1", title="Abstract ready")
        in_flight = Publication(id="W2", title="Partial",
                                schema_version=2, source_records=[first, second])
        self.prepared.upsert_models("publications", [in_flight, ready])
        cache = PdfStore(self.db, self.config.pdf_dir)
        first_pdf = _pdf("already-parsed")
        cache.save(first.key, first_pdf)
        cache.save(second.key, b"broken")
        started, release = threading.Event(), threading.Event()
        stage = CodeLinksStage(self.prepared, self.raw, self.config)

        def get_pdf(url):
            self.assertEqual(url, second.pdf_urls[0])
            started.set()
            release.wait(timeout=3)
            return _pdf("later")

        modify_model = self.prepared.modify_model
        interrupted = False

        def cancel(entity, identifier, model, change, **options):
            nonlocal interrupted
            if entity == "repo_links" and identifier == "W1" and not interrupted:
                self.assertTrue(started.wait(timeout=2))
                interrupted = True
                release.set()
                raise KeyboardInterrupt
            return modify_model(entity, identifier, model, change, **options)

        with (self.stub_downloads(stage, get_pdf),
              patch.object(self.prepared, "modify_model", side_effect=cancel),
              patch("pauk.pipeline.stages.code_links._extract_pdf", wraps=_extract_pdf) as parsed,
              self.assertRaises(KeyboardInterrupt)):
            stage.run()
            parsed.assert_any_call(first_pdf)
        self.assertTrue(cache.exists(first.key))
        [row] = self.prepared.get_models("repo_links", ["W2"], RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/already-parsed"])
        [pub] = self.prepared.get_models("publications", ["W2"], Publication)
        self.assertNotIn("code_links", pub.processing)

    def test_expired_redirects_are_processed_in_deadline_order(self):
        target = "https://target.test/busy.pdf"
        first, second = "https://first.test/redirect", "https://second.test/redirect"
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Busy destination", pdf_urls=[target]),
            Publication(id="W2", title="First redirect", pdf_urls=[first]),
            Publication(id="W3", title="Second redirect", pdf_urls=[second]),
        ])
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 3, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        perform = stage._perform_pdf_io
        first_queued, finish_both = threading.Event(), threading.Event()
        clock = _Clock()
        dispatched = []

        def push(queue, entry):
            heappush(queue, entry)
            ready_at, _, _, task = entry
            if ready_at == clock.now:
                if task.url == first:
                    first_queued.set()
                elif task.url == second:
                    clock.now += 3

        def dispatch(task):
            if not isinstance(task, _PdfRequest):
                return perform(task)
            if task.url == target:
                self.assertTrue(finish_both.wait(timeout=3))
                return _pdf("busy-target")
            if task.state.prepared is None:
                if task.url == second:
                    self.assertTrue(first_queued.wait(timeout=2))
                task.state.deadline = clock.now + (1 if task.url == first else 2)
                task.state.prepared = requests.Request("GET", "https://target.test/redirected.pdf").prepare()
                raise RequestDeferred(clock.now)
            self.assertGreaterEqual(clock.now, task.state.deadline)
            dispatched.append(task.url)
            if len(dispatched) == 2:
                finish_both.set()
            raise HttpRequestError("GET", task.url, cause_type="download deadline exceeded")

        with (patch.object(stage, "_perform_pdf_io", side_effect=dispatch),
              patch("pauk.pipeline.stages.code_links.monotonic", clock),
              patch("pauk.pipeline.stages.code_links.heappush", side_effect=push)):
            self.assertEqual(stage.run()["publications"], 3)
        self.assertEqual(dispatched, [first, second])

    def test_full_network_window_allows_a_cached_publication_to_complete(self):
        records = [
            Publication(id="W1", title="First network", pdf_urls=["https://first.test/slow.pdf"]),
            Publication(id="W2", title="Second network", pdf_urls=["https://second.test/slow.pdf"]),
            Publication(id="W3", title="Cached"),
        ]
        self.prepared.upsert_models("publications", records)
        PdfStore(self.db, self.config.pdf_dir).save("W3", _pdf("cached"))
        saved, observations = threading.Event(), []

        def hold(url):
            was_saved = saved.wait(timeout=2)
            observations.append((url, was_saved))
            return _pdf("downloaded")

        def progress(_label, _done, _total):
            if next(self.prepared.get_models("repo_links", ["W3"], RepoLink), None):
                saved.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with self.stub_downloads(stage, hold):
            self.assertEqual(stage.run()["publications"], 3)
        self.assertTrue(saved.is_set())
        self.assertEqual(len(observations), 2)
        self.assertTrue(all(value for _, value in observations), observations)

    def test_long_same_host_queue_keeps_cache_and_other_host_moving_with_bounded_work(self):
        slow = "https://first.test/0.pdf"
        fast = "https://second.test/other.pdf"
        records = [Publication(id=f"W{i:02}", title="Paper", pdf_urls=[f"https://first.test/{i}.pdf"])
                   for i in range(60)]
        self.prepared.upsert_models("publications", [*records, Publication(id="W100", title="Other", pdf_urls=[fast])])
        cached_id = records[-1].id
        PdfStore(self.db, self.config.pdf_dir).save(cached_id, _pdf("cached"))
        both_saved, slow_finished = threading.Event(), threading.Event()
        observed, pending_sizes, requests = [], [], []

        def download(url):
            requests.append(url)
            if url == slow:
                observed.append(both_saved.wait(timeout=2))
                slow_finished.set()
            return _pdf("downloaded")

        def progress(_label, done, _total):
            if done and self.db.repo_links.count_documents({"_id": {"$in": [cached_id, "W100"]}}) == 2:
                both_saved.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        original_workflow = stage._pdf_workflow

        def workflow(publication, previous, partial):
            if not slow_finished.is_set():
                pending_sizes.append(len(partial) + 1)
            return (yield from original_workflow(publication, previous, partial))

        with (self.stub_downloads(stage, download), patch.object(stage, "_pdf_workflow", side_effect=workflow)):
            self.assertEqual(stage.run()["publications"], 61)

        self.assertEqual(observed, [True])
        self.assertLessEqual(max(pending_sizes), 2 * config.code_links_concurrency)
        self.assertNotIn(records[-1].pdf_urls[0], requests)
        self.assertEqual(requests.count(fast), 1)

    def test_waiting_partial_cache_hits_only_keep_one_probe_in_memory(self):
        records = [Publication(id=f"W{i:02}", title="Paper", arxiv_sources=[
            ArxivSource(url=f"https://arxiv.org/pdf/2601.{i:05}"),
        ]) for i in range(1, 13)]
        self.prepared.upsert_models("publications", records)
        cache = PdfStore(self.db, self.config.pdf_dir)
        cached_pdf = _pdf("cached")
        for publication in records:
            cache.save(publication.id, cached_pdf)
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        release = threading.Event()
        peak, observation = [], []
        original_workflow = stage._pdf_workflow
        first_url = records[0].arxiv_sources[0].url

        def workflow(publication, previous, partial):
            peak.append(len(partial) + 1)
            return (yield from original_workflow(publication, previous, partial))

        def observe_wait(pending, *, timeout, return_when):
            if timeout and not observation:
                observation.append(max(peak))
                release.set()
            return wait(pending, timeout=timeout, return_when=return_when)

        def download(url):
            if url == first_url:
                self.assertTrue(release.wait(timeout=2))
            return _pdf("arxiv"), url

        with (self.stub_downloads(stage, download), patch.object(stage, "_pdf_workflow", side_effect=workflow),
              patch("pauk.pipeline.stages.code_links.wait", side_effect=observe_wait)):
            self.assertEqual(stage.run()["publications"], len(records))

        self.assertEqual(observation, [2])  # One active download and one cache probe.
        self.assertLessEqual(max(peak), 2 * config.code_links_concurrency)

    def test_complete_cache_hit_still_runs_behind_waiting_partial_cache_hits(self):
        def primary_url(number):
            return f"https://arxiv.org/pdf/2501.{number:05}"

        records = [Publication(id=f"W{i:02}", title="Paper", pdf_urls=[primary_url(i)], arxiv_sources=[
            ArxivSource(url=f"https://arxiv.org/pdf/2601.{i:05}"),
        ]) for i in range(1, 13)]
        cached = Publication(id="W60", title="Cache only", pdf_urls=[primary_url(60)])
        self.prepared.upsert_models("publications", [*records, cached])
        cache = PdfStore(self.db, self.config.pdf_dir)
        for publication in records:
            cache.save(publication.id, _pdf("first-source"))
        cache.save(cached.id, _pdf("complete-cache"))
        cached_saved = threading.Event()
        observations = []
        first_url = records[0].arxiv_sources[0].url

        def progress(_label, done, _total):
            if done and self.db.repo_links.find_one({"_id": cached.id}):
                cached_saved.set()

        def download(url):
            if url == first_url:
                observations.append(cached_saved.wait(timeout=2))
            return _pdf("arxiv"), url

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with self.stub_downloads(stage, download):
            self.assertEqual(stage.run()["publications"], len(records) + 1)

        self.assertEqual(observations, [True])
        [links] = self.prepared.get_models("repo_links", [cached.id], RepoLink)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/complete-cache"])

    def test_partial_cache_hits_do_not_block_a_ready_request_hidden_behind_the_same_host(self):
        records = [Publication(id=f"W{i:02}", title="Paper", pdf_urls=[f"https://arxiv.org/pdf/2501.{i:05}"],
                               arxiv_sources=[ArxivSource(url=f"https://arxiv.org/pdf/2601.{i:05}")])
                   for i in range(1, 13)]
        first = PublicationSourceRecord(source="openalex", source_id="W60", type="article",
                                        pdf_urls=["https://arxiv.org/pdf/2501.00060"])
        other_url = "https://second.test/ready.pdf"
        second = PublicationSourceRecord(source="openalex", source_id="W61", type="preprint", pdf_urls=[other_url])
        ready = build_publication("W60", [first, second])
        self.prepared.upsert_models("publications", [*records, ready])
        cache = PdfStore(self.db, self.config.pdf_dir)
        data = _pdf("cached")
        for key in [*(pub.id for pub in records), first.key]:
            cache.save(key, data)
        cache.save(second.key, b"corrupt PDF")
        second_started = threading.Event()
        observations = []
        first_url = records[0].arxiv_sources[0].url

        def download(url):
            if url == other_url:
                second_started.set()
                return _pdf("other-host")
            if url == first_url:
                observations.append(second_started.wait(timeout=2))
            return _pdf("arxiv"), url

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        with self.stub_downloads(stage, download):
            self.assertEqual(stage.run()["publications"], len(records) + 1)

        self.assertEqual(observations, [True])
        [links] = self.prepared.get_models("repo_links", [ready.id], RepoLink)
        self.assertCountEqual([link.url for link in links.links], [
            "https://github.com/org/cached", "https://github.com/org/other-host",
        ])

    def test_first_request_denied_by_shared_limiter_releases_the_workflow(self):
        records = [Publication(id=f"W{i:02}", title="Paper", pdf_urls=[f"https://busy{i}.test/paper.pdf"])
                   for i in range(1, 5)]
        other_url = "https://second.test/ready.pdf"
        ready = Publication(id="W60", title="Other host", pdf_urls=[other_url])
        self.prepared.upsert_models("publications", [*records, ready])
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        clock = _Clock()
        resume_at = clock.now + 1
        start_times = []

        def download(url):
            if url == other_url:
                start_times.append(clock.now)
            elif clock.now < resume_at:
                raise RequestDeferred(resume_at, host=urlsplit(url).hostname)
            return _pdf("downloaded")

        def advance_clock(delay):
            clock.now += delay

        with (self.stub_downloads(stage, download), patch("pauk.pipeline.stages.code_links.monotonic", clock),
              patch("pauk.pipeline.stages.code_links.sleep", side_effect=advance_clock)):
            self.assertEqual(stage.run()["publications"], len(records) + 1)

        self.assertEqual(len(start_times), 1)
        self.assertLess(start_times[0], resume_at)

    def test_waiting_retries_leave_room_for_a_ready_source_on_another_host(self):
        self.assert_ready_source_precedes_retries(primary="none")

    def test_waiting_retries_with_partial_results_leave_room_for_another_host(self):
        self.assert_ready_source_precedes_retries(primary="cached")

    def test_partial_results_release_window_when_their_fallback_hosts_converge(self):
        self.assert_ready_source_precedes_retries(primary="downloaded")

    def assert_ready_source_precedes_retries(self, *, primary):
        slow_host = "https://first.test"
        publisher_host = "https://publisher.test" if primary == "downloaded" else slow_host
        other_url = "https://second.test/ready.pdf"
        cache = PdfStore(self.db, self.config.pdf_dir)
        retry_urls = [f"{slow_host}/{i}.pdf" for i in range(1, 13)]
        records = []
        publisher_urls = []
        for i, retry_url in enumerate(retry_urls, start=1):
            publication_id = f"W{i:02}"
            if primary == "none":
                records.append(Publication(id=publication_id, title="Paper", pdf_urls=[retry_url]))
                continue
            primary_record = PublicationSourceRecord(source="openalex", source_id=publication_id, type="article",
                                                     pdf_urls=[f"{publisher_host}/primary-{i}.pdf"])
            supplement = PublicationSourceRecord(source="openalex", source_id=f"W{100 + i}", type="preprint",
                                                 pdf_urls=[retry_url])
            records.append(build_publication(publication_id, [primary_record, supplement]))
            if primary == "cached":
                cache.save(primary_record.key, _pdf("publisher"))
            else:
                publisher_urls.extend(primary_record.pdf_urls)
            cache.save(supplement.key, b"corrupt PDF")
        first = PublicationSourceRecord(source="openalex", source_id="W60", type="article",
                                        pdf_urls=[f"{publisher_host}/cached.pdf"])
        second = PublicationSourceRecord(source="openalex", source_id="W61", type="preprint", pdf_urls=[other_url])
        ready = build_publication("W60", [first, second])
        self.prepared.upsert_models("publications", [*records, ready])
        cache.save(first.key, _pdf("cached"))
        cache.save(second.key, b"corrupt PDF")
        clock = _Clock()
        resume_at = clock.now + 1
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        perform = stage._perform_pdf_io
        attempts = Counter()
        started = []

        def dispatch(task):
            if not isinstance(task, _PdfRequest):
                return perform(task)
            attempts[task.url] += 1
            if task.url == other_url:
                started.append(clock.now)
            elif task.url in publisher_urls:
                return _pdf("publisher")
            elif task.state.attempt == 0:
                task.state.attempt = 1
                raise RequestDeferred(resume_at)
            return _pdf("downloaded")

        def advance_clock(delay):
            clock.now += delay

        def collect_result(pending, *, timeout, return_when):
            return wait(pending, timeout=max(0.01, timeout), return_when=return_when)

        with (patch.object(stage, "_perform_pdf_io", side_effect=dispatch),
              patch("pauk.pipeline.stages.code_links.monotonic", clock),
              patch("pauk.pipeline.stages.code_links.sleep", side_effect=advance_clock),
              patch("pauk.pipeline.stages.code_links.wait", side_effect=collect_result)):
            self.assertEqual(stage.run()["publications"], len(records) + 1)

        self.assertEqual(len(started), 1)
        self.assertLess(started[0], resume_at)
        self.assertEqual(attempts, Counter({**dict.fromkeys(retry_urls, 2), **dict.fromkeys(publisher_urls, 1), other_url: 1}))
        if primary != "none":
            [links] = self.prepared.get_models("repo_links", ["W01"], RepoLink)
            self.assertCountEqual([link.url for link in links.links], [
                "https://github.com/org/publisher", "https://github.com/org/downloaded",
            ])
        self.assertEqual(list(self.config.pdf_dir.glob(".code-links-*")), [])

    def test_cached_arxiv_pdf_finishes_while_related_publication_waits_for_publisher(self):
        arxiv = "https://arxiv.org/pdf/2601.01234v1"
        publisher = "https://publisher.test/slow.pdf"
        records = [
            Publication(id="W1", title="Article", pdf_urls=[publisher], arxiv_sources=[ArxivSource(url=arxiv)]),
            Publication(id="W2", title="Cached preprint", pdf_urls=[arxiv]),
        ]
        self.prepared.upsert_models("publications", records)
        PdfStore(self.db, self.config.pdf_dir).save("W2", _pdf("preprint"), source_url=arxiv)
        cached_saved = threading.Event()
        observed = []

        def progress(_label, _done, _total):
            if self.db.repo_links.find_one({"_id": "W2"}):
                cached_saved.set()

        def download(url):
            self.assertEqual(url, publisher)
            observed.append(cached_saved.wait(timeout=2))
            return _pdf("article")

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with self.stub_downloads(stage, download):
            self.assertEqual(stage.run()["publications"], 2)

        self.assertEqual(observed, [True])

    def test_arxiv_waiter_reuses_the_pdf_after_finishing_its_own_primary_source(self):
        self.assert_arxiv_waiter_reuses_pdf(repair_preprint=False)

    def test_arxiv_waiter_checks_the_repaired_preprint_cache_before_downloading(self):
        self.assert_arxiv_waiter_reuses_pdf(repair_preprint=True)

    def assert_arxiv_waiter_reuses_pdf(self, *, repair_preprint):
        arxiv = "https://arxiv.org/pdf/2601.01234v1"
        publisher = "https://publisher.test/paper.pdf"
        if repair_preprint:
            first = Publication(id="W1", title="Native preprint", type="preprint", pdf_urls=[arxiv])
            PdfStore(self.db, self.config.pdf_dir).save("W1", b"corrupt PDF", source_url=arxiv)
        else:
            first = Publication(id="W1", title="First", arxiv_sources=[ArxivSource(url=arxiv)])
        self.prepared.upsert_models("publications", [
            first,
            Publication(id="W2", title="Second", pdf_urls=[publisher], arxiv_sources=[ArxivSource(url=arxiv)]),
        ])
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 2}))
        stage = CodeLinksStage(self.prepared, self.raw, config)
        download_arxiv = stage._download_arxiv
        other_needs_arxiv = threading.Event()
        observed = []

        def arxiv_request(publication, *args, **kwargs):
            if publication.id == "W2":
                other_needs_arxiv.set()
            return (yield from download_arxiv(publication, *args, **kwargs))

        def download(url):
            if url == arxiv:
                observed.append(other_needs_arxiv.wait(timeout=2))
                return _pdf("preprint"), arxiv
            return _pdf("article")

        with (self.stub_downloads(stage, download), patch.object(stage, "_download_arxiv", side_effect=arxiv_request)):
            self.assertEqual(stage.run()["publications"], 2)

        self.assertEqual(observed, [True])
        [links] = self.prepared.get_models("repo_links", ["W2"], RepoLink)
        self.assertCountEqual([occurrence.pdf_id for link in links.links for occurrence in link.occurrences],
                              ["W2", "W1" if repair_preprint else arxiv])

    def test_ctrl_c_while_receiving_a_finished_cache_write_keeps_its_evidence(self):
        url = "https://first.test/paper.pdf"
        publication = Publication(id="W1", title="Paper", pdf_urls=[url])
        self.prepared.upsert_models("publications", [publication])
        stage = CodeLinksStage(self.prepared, self.raw, self.config)
        pdf = _pdf("already-written")
        future_result = Future.result
        interrupted = False

        def interrupt_after_write(future, *args, **kwargs):
            nonlocal interrupted
            data = future_result(future, *args, **kwargs)
            if data is None and not interrupted:
                interrupted = True
                raise KeyboardInterrupt
            return data

        with (self.stub_downloads(stage, lambda _url: pdf), patch.object(Future, "result", interrupt_after_write),
              self.assertRaises(KeyboardInterrupt)):
            stage.run()

        self.assertTrue(interrupted)
        self.assertTrue(PdfStore(self.db, self.config.pdf_dir).exists(publication.id))
        [links] = self.prepared.get_models("repo_links", [publication.id], RepoLink)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/already-written"])


    def test_waiting_for_admission_does_not_spend_the_attempt_deadline(self):
        records = [Publication(id=f"W{i}", title="paper", pdf_urls=[self.url + "/pdf"]) for i in range(8)]
        self.prepared.write_models("publications", records)
        limiter = self.client.rate_limiter
        with limiter.slot("127.0.0.1", RateLimit()):
            limiter.pause("127.0.0.1", 0.6)
        config = Settings(**(self.config.__dict__ | {"pdf_host_concurrency": 1, "pdf_download_deadline": 0.3}))
        calls = []
        original = HttpClient.get_bytes

        def fetch(client, url, **kwargs):
            calls.append(url)
            return original(client, url, **kwargs)

        with patch.object(HttpClient, "get_bytes", fetch):
            CodeLinksStage(self.prepared, self.raw, config=config).run()
        self.assertEqual(len(calls), len(records) + 1)
        self.assertEqual(self.server.counts["/pdf"], len(records))
        for publication in self.prepared.read_models("publications", Publication):
            self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)

    def test_network_starts_before_all_publication_caches_are_checked(self):
        records = [Publication(id=f"W{i}", title="paper", pdf_urls=[self.url + "/held"]) for i in range(2)]
        self.prepared.write_models("publications", records)
        store = PdfStore(self.db, self.config.pdf_dir)
        find = store.pointers.find_one

        def find_one(query, *args, **kwargs):
            if query.get("_id") == "W1":
                self.assertTrue(self.server.held.wait(1))
                self.server.release.set()
            return find(query, *args, **kwargs)

        with patch.object(store.pointers, "find_one", side_effect=find_one):
            CodeLinksStage(self.prepared, self.raw, config=self.config).run()
        self.assertEqual(self.server.counts["/held"], len(records))

    def test_a_paused_redirect_target_can_exhaust_the_started_attempt(self):
        target = self.url.replace("127.0.0.1", "localhost") + "/redirect-target"
        with self.client.rate_limiter.slot("localhost", RateLimit()):
            self.client.rate_limiter.pause("localhost", 2)
        self.prepared.write_models("publications", [
            Publication(id="W1", title="paper", pdf_urls=[self.url + "/redirect?to=" + quote(target, safe="")])
        ])
        config = Settings(**(self.config.__dict__ | {"pdf_download_deadline": 0.3}))
        CodeLinksStage(self.prepared, self.raw, config=config).run()
        saved = next(self.prepared.read_models("publications", Publication))
        self.assertIn("deadline", saved.processing["code_links"].error)
        self.assertEqual(self.server.counts["/redirect"], 1)
        self.assertEqual(self.server.counts["/redirect-target"], 0)

    def _check_fallback_releases_the_previous_host(self, *, crawler):
        other = self.url.replace("127.0.0.1", "localhost")
        urls = [self.url + "/refused"] if crawler else [self.url + "/refused", other + "/held"]
        self.prepared.write_models("publications", [
            Publication(id="W1", title="fallback", pdf_urls=urls,
                        doi="https://doi.org/10.1/held" if crawler else None),
            Publication(id="W2", title="same initial host", pdf_urls=[self.url + "/pdf"]),
        ])
        observed = []

        def progress(_label, done, _total):
            if done and not observed:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                self.assertIn("code_links", rows["W2"].processing)
                self.assertEqual(rows["W2"].processing["code_links"].status, ProcessingStatus.COMPLETED)
                self.assertNotIn("code_links", rows["W1"].processing)
                observed.append(done)
                self.server.release.set()

        config = Settings(**(self.config.__dict__ | {
            "code_links_concurrency": 2, "pdf_host_concurrency": 1,
            "pdf_crawler_url": other + "/api" if crawler else "",
        }))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 2)
        self.assertTrue(observed)
        self.assertEqual(self.server.counts["/refused"], 1)
        self.assertTrue(all(row.processing["code_links"].status == ProcessingStatus.COMPLETED
                            for row in self.prepared.read_models("publications", Publication)))

    def test_an_alternative_pdf_source_releases_the_first_host(self):
        self._check_fallback_releases_the_previous_host(crawler=False)

    def test_the_crawler_fallback_releases_the_first_host(self):
        self._check_fallback_releases_the_previous_host(crawler=True)

    def test_converging_fallbacks_do_not_occupy_workers_waiting_for_the_same_host(self):
        other = self.url.replace("127.0.0.1", "localhost")
        self.prepared.write_models("publications", [
            Publication(id=identifier, title="fallback", pdf_urls=[self.url + "/refused", other + "/held"])
            for identifier in ("W1", "W2")
        ] + [Publication(id="W3", title="available host", pdf_urls=[self.url + "/pdf"])])
        observed = []

        def progress(_label, done, _total):
            if done and not observed:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                self.assertEqual(rows["W3"].processing["code_links"].status, ProcessingStatus.COMPLETED)
                self.assertNotIn("code_links", rows["W1"].processing)
                self.assertNotIn("code_links", rows["W2"].processing)
                observed.append(done)
                self.server.release.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 3)
        self.assertTrue(observed)

    def test_a_fallback_waiting_for_a_busy_host_leaves_a_worker_for_an_available_host(self):
        other = self.url.replace("127.0.0.1", "localhost")
        self.prepared.write_models("publications", [
            Publication(id="W1", title="fallback", pdf_urls=[self.url + "/refused", other + "/held"]),
            Publication(id="W2", title="busy fallback host", pdf_urls=[other + "/held"]),
            Publication(id="W3", title="first fast", pdf_urls=[self.url + "/pdf"]),
            Publication(id="W4", title="next fast", pdf_urls=[self.url + "/pdf"]),
        ])
        observed = []

        def progress(_label, done, _total):
            if done and not observed:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                if "code_links" in rows["W2"].processing:
                    self.assertIn("code_links", rows["W4"].processing)
                if "code_links" in rows["W4"].processing:
                    self.assertEqual(rows["W4"].processing["code_links"].status, ProcessingStatus.COMPLETED)
                    self.assertNotIn("code_links", rows["W2"].processing)
                    observed.append(done)
                    self.server.release.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 4)
        self.assertTrue(observed)
        self.assertTrue(all(row.processing["code_links"].status == ProcessingStatus.COMPLETED
                            for row in self.prepared.read_models("publications", Publication)))

    def test_fast_results_are_saved_and_replaced_before_a_slow_first_pdf_finishes(self):
        self.prepared.write_models("publications", [
            Publication(id="W1", title="slow", pdf_urls=[self.url + "/held"]),
            Publication(id="W2", title="fast", pdf_urls=[self.url + "/pdf"]),
            Publication(id="W3", title="next", pdf_urls=[self.url + "/pdf"]),
        ])
        seen = []

        def progress(_label, done, _total):
            if done == 2:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                self.assertIn("code_links", rows["W2"].processing)
                self.assertIn("code_links", rows["W3"].processing)
                self.assertNotIn("code_links", rows["W1"].processing)
                seen.append(done)
                self.server.release.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 2}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        original = _extract_pdf

        def extract(data):
            self.assertIs(threading.current_thread(), threading.main_thread())
            return original(data)

        with patch("pauk.pipeline.stages.code_links._extract_pdf", side_effect=extract):
            self.assertEqual(stage.run()["publications"], 3)
        self.assertTrue(seen)
        self.assertTrue(all(row.processing["code_links"].status == ProcessingStatus.COMPLETED
                            for row in self.prepared.read_models("publications", Publication)))

    def test_a_slow_cache_write_does_not_block_another_publication(self):
        self.prepared.write_models("publications", [
            Publication(id="W1", title="slow cache", pdf_urls=[self.url + "/pdf"]),
            Publication(id="W2", title="fast cache", pdf_urls=[self.url + "/after-cache"]),
        ])
        config = Settings(**(self.config.__dict__ | {
            "code_links_concurrency": 2, "pdf_read_timeout": 3, "pdf_download_deadline": 5,
        }))
        store = PdfStore(self.db, config.pdf_dir)
        original_save = store.save
        observed = []

        def save(identifier, data, **options):
            if identifier == "W1":
                self.server.held.set()
                if not self.server.release.wait(2):
                    raise RuntimeError("cache write blocked the coordinator")
            return original_save(identifier, data, **options)

        def progress(_label, done, _total):
            if done and not observed:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                self.assertEqual(rows["W2"].processing["code_links"].status, ProcessingStatus.COMPLETED)
                self.assertNotIn("code_links", rows["W1"].processing)
                observed.append(done)
                self.server.release.set()

        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with patch("pauk.pipeline.stages.code_links.PdfStore", return_value=store), patch.object(store, "save", side_effect=save):
            self.assertEqual(stage.run()["publications"], 2)
        self.assertTrue(observed)

    def test_one_host_does_not_fill_the_pool_while_other_hosts_are_ready(self):
        other = self.url.replace("127.0.0.1", "localhost")
        self.prepared.write_models("publications", [
            Publication(id="W1", title="slow", pdf_urls=[self.url + "/held"]),
            Publication(id="W2", title="same host", pdf_urls=[self.url + "/pdf"]),
            Publication(id="W3", title="other host", pdf_urls=[other + "/pdf"]),
        ])

        def progress(_label, done, _total):
            if done:
                self.assertIsNotNone(self.db.publications.find_one({"_id": "W3", "_processing.code_links.status": "completed"}))
                self.server.release.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 3)

    def test_cache_write_retries_reuse_the_same_pdf_without_trying_another_url(self):
        for recover in (True, False):
            with self.subTest(recover=recover):
                self.server.counts.clear()
                identifier = "W-recover" if recover else "W-fail"
                self.prepared.write_models("publications", [Publication(
                    id=identifier, title="paper", abstract="Code: https://github.com/org/abstract",
                    pdf_urls=[self.url + "/pdf", self.url + "/chunked-gzip"],
                )])
                store = PdfStore(self.db, self.config.pdf_dir)
                original_save = store.save
                attempts = []

                def save(publication_id, data, *, attempts=attempts, recover=recover, original_save=original_save,
                         **options):
                    attempts.append((publication_id, data))
                    if not recover:
                        raise OSError("cache unavailable")
                    if len(attempts) == 1:
                        raise AutoReconnect("cache unavailable")
                    return original_save(publication_id, data, **options)

                with patch("pauk.pipeline.stages.code_links.PdfStore", return_value=store), patch.object(
                    store, "save", side_effect=save,
                ):
                    CodeLinksStage(self.prepared, self.raw, config=self.config).run()
                self.assertEqual(attempts, [(identifier, self.server.pdf)] * 2)
                self.assertEqual(self.server.counts["/pdf"], 1)
                self.assertEqual(self.server.counts["/chunked-gzip"], 0)
                publication = next(self.prepared.read_models("publications", Publication))
                expected = ProcessingStatus.COMPLETED if recover else ProcessingStatus.FAILED
                self.assertEqual(publication.processing["code_links"].status, expected)
                links = next(self.prepared.read_models("repo_links", RepoLink))
                self.assertIn("https://github.com/org/abstract", [link.url for link in links.links])
                if recover:
                    self.assertEqual(store.read(identifier), self.server.pdf)
                else:
                    self.assertIn("cache unavailable", publication.processing["code_links"].error)
                    self.assertFalse(store.exists(identifier))

    def test_initial_sources_are_interleaved_when_the_host_cap_can_fill_the_pool(self):
        other = self.url.replace("127.0.0.1", "localhost")
        self.prepared.write_models("publications", [
            Publication(id="W1", title="slow", pdf_urls=[self.url + "/held"]),
            Publication(id="W2", title="same slow host", pdf_urls=[self.url + "/held"]),
            Publication(id="W3", title="other host", pdf_urls=[other + "/pdf"]),
        ])
        observed = []

        def progress(_label, done, _total):
            if done and not observed:
                rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
                self.assertIn("code_links", rows["W3"].processing)
                self.assertNotIn("code_links", rows["W1"].processing)
                self.assertNotIn("code_links", rows["W2"].processing)
                observed.append(done)
                self.server.release.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 2, "pdf_host_concurrency": 2}))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 3)
        self.assertTrue(observed)

    def test_cancellation_retains_completed_rows_and_does_not_mark_pending_rows_failed(self):
        self.prepared.write_models("publications", [
            Publication(id="W1", title="slow", pdf_urls=[self.url + "/drip"]),
            Publication(id="W2", title="fast", pdf_urls=[self.url + "/pdf"]),
        ])

        def progress(_label, done, _total):
            if done:
                raise RuntimeError("stop requested")

        stage = CodeLinksStage(self.prepared, self.raw, config=self.config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with self.assertRaisesRegex(RuntimeError, "stop requested"):
            stage.run()
        rows = {row.id: row for row in self.prepared.read_models("publications", Publication)}
        self.assertNotIn("code_links", rows["W1"].processing)
        self.assertEqual(rows["W2"].processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(len(list(self.prepared.read_models("repo_links", RepoLink))), 1)
        self.assertTrue(all(client._cancelled.is_set() and not client._active_reads for client in stage.http._clients))
        rows["W1"].pdf_urls = [self.url + "/pdf"]
        self.prepared.upsert_models("publications", [rows["W1"]])
        resumed = CodeLinksStage(self.prepared, self.raw, config=self.config).run()
        self.assertEqual(resumed["publications"], 1)
        saved = {row.id: row for row in self.prepared.read_models("publications", Publication)}
        self.assertEqual(set(saved), {"W1", "W2"})
        self.assertEqual(saved["W2"].processing["code_links"].attempts, 1)

    def test_a_retry_pause_leaves_the_worker_free_for_another_host(self):
        other = self.url.replace("127.0.0.1", "localhost")
        self.prepared.write_models("publications", [
            Publication(id="W1", title="rate limited", pdf_urls=[self.url + "/pause-once"]),
            Publication(id="W2", title="ready", pdf_urls=[other + "/pdf"]),
        ])
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 1, "pdf_retries": 1}))
        first = []

        def progress(_label, done, _total):
            if done == 1 and not first:
                first.extend(row.id for row in self.prepared.read_models("publications", Publication)
                             if "code_links" in row.processing)
                self.assertEqual(self.server.counts["/pause-once"], 1)

        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 2)
        self.assertEqual(first, ["W2"])
        self.assertEqual(self.server.counts["/pause-once"], 2)

    def test_a_paused_redirect_target_does_not_block_the_worker_or_repeat_the_redirect(self):
        target = self.url.replace("127.0.0.1", "localhost") + "/redirect-target"
        self.client.rate_limiter._state("localhost", RateLimit())
        self.client.rate_limiter.pause("localhost", 0.5)
        self.prepared.write_models("publications", [
            Publication(id="W1", title="redirect", pdf_urls=[self.url + "/redirect?to=" + quote(target, safe="")]),
            Publication(id="W2", title="ready", pdf_urls=[self.url + "/pdf"]),
        ])
        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 1}))
        first = []

        def progress(_label, done, _total):
            if done == 1 and not first:
                first.extend(row.id for row in self.prepared.read_models("publications", Publication)
                             if "code_links" in row.processing)

        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        self.assertEqual(stage.run()["publications"], 2)
        self.assertEqual(first, ["W2"])
        self.assertEqual(self.server.counts["/redirect"], 1)
        self.assertEqual(self.server.counts["/redirect-target"], 1)

    def test_a_redirect_releases_the_source_host_while_the_target_is_read(self):
        target = self.url.replace("127.0.0.1", "localhost") + "/held"
        self.prepared.write_models("publications", [
            Publication(id="W1", title="redirect", pdf_urls=[self.url + "/redirect?to=" + quote(target, safe="")]),
            Publication(id="W2", title="same source host", pdf_urls=[self.url + "/pdf"]),
        ])
        finished = threading.Event()

        def progress(_label, done, _total):
            if done:
                finished.set()

        config = Settings(**(self.config.__dict__ | {
            "code_links_concurrency": 2, "pdf_host_concurrency": 1,
            "pdf_download_deadline": 5, "pdf_read_timeout": 5,
        }))
        stage = CodeLinksStage(self.prepared, self.raw, config=config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(stage.run)
            try:
                self.assertTrue(self.server.held.wait(1), "redirect target did not start")
                self.assertTrue(finished.wait(1), "source host did not finish while target was held")
                with self.server.lock:
                    self.assertEqual(self.server.active["localhost"], 1)
                    self.assertEqual(self.server.counts["/pdf"], 1)
            finally:
                self.server.release.set()
            self.assertEqual(run.result(timeout=2)["publications"], 2)
        self.assertEqual(self.server.counts["/redirect"], 1)
        self.assertEqual(self.server.counts["/held"], 1)
        self.assertTrue(all(row.processing["code_links"].status == ProcessingStatus.COMPLETED
                            for row in self.prepared.read_models("publications", Publication)))

    def test_cancellation_saves_an_already_cached_pdf_without_reparsing(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="paper", pdf_urls=[self.url + "/pdf"])])
        store = PdfStore(self.db, self.config.pdf_dir)

        def progress(*_args):
            if store.exists("W1"):
                raise RuntimeError("stop requested")

        stage = CodeLinksStage(self.prepared, self.raw, config=self.config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with patch("pauk.pipeline.stages.code_links.PdfStore", return_value=store), self.assertRaisesRegex(RuntimeError, "stop requested"):
            stage.run()
        saved = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, config=self.config).run()["publications"], 0)

    def test_cancellation_saves_a_parsed_pdf_still_waiting_to_be_written(self):
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Paper", pdf_urls=[self.url + "/pdf"]),
        ])
        parsed = False

        def extract(data):
            nonlocal parsed
            result = _extract_pdf(data)
            parsed = True
            return result

        def stop_after_parsing(*_args):
            if parsed:
                raise RuntimeError("stop requested")

        stage = CodeLinksStage(self.prepared, self.raw, self.config, on_progress=stop_after_parsing)
        stage.REPORT_SECONDS = 0
        with (patch("pauk.pipeline.stages.code_links._extract_pdf", side_effect=extract),
              self.assertRaisesRegex(RuntimeError, "stop requested")):
            stage.run()
        self.assertEqual(PdfStore(self.db, self.config.pdf_dir).read("W1"), self.server.pdf)
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
        self.assertEqual(self.server.counts["/pdf"], 1)

    def test_cancellation_saves_a_partial_cache_hit_while_the_only_worker_is_busy(self):
        slow = "https://first.test/slow.pdf"
        arxiv = "https://arxiv.org/pdf/2601.01234"
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Downloading", pdf_urls=[slow]),
            Publication(id="W2", title="Cached primary", arxiv_sources=[ArxivSource(url=arxiv)]),
        ])
        cache = PdfStore(self.db, self.config.pdf_dir)
        cached_pdf = _pdf("cached-primary")
        cache.save("W2", cached_pdf)
        cached_url = "https://github.com/org/cached-primary"
        self.prepared.upsert_models("repo_links", [RepoLink(
            publication_id="W2", links=[CodeLink(url=cached_url, availability="available")],
        )])
        worker_started, probe_parsed, release = threading.Event(), threading.Event(), threading.Event()
        requested = []

        def download(url):
            requested.append(url)
            if url == slow:
                worker_started.set()
                release.wait(timeout=2)
                raise CancelledError
            self.fail(f"unexpected download before cancellation: {url}")

        def extract(data):
            result = _extract_pdf(data)
            if data == cached_pdf:
                self.assertTrue(worker_started.wait(timeout=2))
                probe_parsed.set()
            return result

        def progress(*_args):
            if probe_parsed.is_set():
                release.set()
                raise CancelledError

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with (self.stub_downloads(stage, download),
              patch("pauk.pipeline.stages.code_links._extract_pdf", side_effect=extract),
              self.assertRaises(CancelledError)):
            stage.run()

        self.assertEqual(requested, [slow])
        [row] = self.prepared.get_models("repo_links", ["W2"], RepoLink)
        [link] = row.links
        self.assertEqual(link.url, cached_url)
        self.assertEqual([occurrence.pdf_id for occurrence in link.occurrences], ["W2"])
        self.assertTrue(link.needs_repository_history)
        [pub] = self.prepared.get_models("publications", ["W2"], Publication)
        self.assertEqual(pub.processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(pub.arxiv_sources[0].state.status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(list(self.config.pdf_dir.glob(".code-links-*")), [])

        stage = CodeLinksStage(self.prepared, self.raw, config)
        with self.stub_downloads(stage, lambda url: (_pdf("supplement"), url) if url == arxiv else _pdf()):
            self.assertEqual(stage.run()["publications"], 2)
        [row] = self.prepared.get_models("repo_links", ["W2"], RepoLink)
        self.assertCountEqual([link.url for link in row.links], [
            cached_url, "https://github.com/org/supplement",
        ])
        self.assertEqual([link.url for link in row.links if link.needs_repository_history], [cached_url])

    def test_parked_partial_cache_hit_uses_an_arxiv_pdf_saved_while_waiting(self):
        slow = "https://first.test/slow.pdf"
        arxiv = "https://arxiv.org/pdf/2601.01234"
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Downloading", pdf_urls=[slow]),
            Publication(id="W2", title="Cached primary", arxiv_sources=[ArxivSource(url=arxiv)]),
        ])
        cache = PdfStore(self.db, self.config.pdf_dir)
        cache.save("W2", _pdf("cached-primary"))
        released = threading.Event()
        requested = []

        def download(url):
            requested.append(url)
            self.assertEqual(url, slow)
            self.assertTrue(released.wait(timeout=2))
            return _pdf("downloaded")

        def progress(*_args):
            if not released.is_set() and any(self.config.pdf_dir.glob(".code-links-*/*.json")):
                cache.save_source(arxiv, _pdf("cached-supplement"))
                released.set()

        config = Settings(**(self.config.__dict__ | {"code_links_concurrency": 1}))
        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with self.stub_downloads(stage, download):
            self.assertEqual(stage.run()["publications"], 2)

        self.assertEqual(requested, [slow])
        [row] = self.prepared.get_models("repo_links", ["W2"], RepoLink)
        self.assertCountEqual([link.url for link in row.links], [
            "https://github.com/org/cached-primary", "https://github.com/org/cached-supplement",
        ])

    def test_cancellation_saves_cached_evidence_after_the_first_request_is_deferred(self):
        first = PublicationSourceRecord(source="openalex", source_id="W1", type="article",
                                        pdf_urls=["https://first.test/primary.pdf"])
        second = PublicationSourceRecord(source="openalex", source_id="W2", type="preprint",
                                         pdf_urls=["https://second.test/alternate.pdf"])
        self.prepared.upsert_models("publications", [build_publication("W1", [first, second])])
        cache = PdfStore(self.db, self.config.pdf_dir)
        cache.save(first.key, _pdf("cached-primary"))
        cache.save(second.key, b"corrupt PDF")
        deferred = False

        def download(url):
            self.assertEqual(url, second.pdf_urls[0])
            raise RequestDeferred(time.monotonic() + 60, host="second.test")

        def observe_wait(pending, *, timeout, return_when):
            nonlocal deferred
            done, waiting = wait(pending, timeout=timeout, return_when=return_when)
            deferred |= bool(done)
            return done, waiting

        def progress(*_args):
            if deferred:
                raise CancelledError

        stage = CodeLinksStage(self.prepared, self.raw, self.config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with (self.stub_downloads(stage, download), self.assertRaises(CancelledError),
              patch("pauk.pipeline.stages.code_links.wait", side_effect=observe_wait)):
            stage.run()

        [row] = self.prepared.get_models("repo_links", ["W1"], RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/cached-primary"])
        [pub] = self.prepared.get_models("publications", ["W1"], Publication)
        self.assertNotIn("code_links", pub.processing)

    def test_cancellation_saves_checkpointed_evidence_and_resumes_the_missing_pdf(self):
        self.assert_checkpoint_cancellation(interrupt_during_write=False)

    def test_ctrl_c_after_writing_checkpoint_keeps_parsed_evidence(self):
        self.assert_checkpoint_cancellation(interrupt_during_write=True)

    def assert_checkpoint_cancellation(self, *, interrupt_during_write):
        first_url = "https://first.test/primary.pdf"
        second_url = "https://second.test/alternate.pdf"
        first = PublicationSourceRecord(source="openalex", source_id="W1", type="article", pdf_urls=[first_url])
        second = PublicationSourceRecord(source="openalex", source_id="W2", type="preprint", pdf_urls=[second_url])
        self.prepared.upsert_models("publications", [build_publication("W1", [first, second])])
        PdfStore(self.db, self.config.pdf_dir).save(second.key, b"corrupt PDF")

        def progress(*_args):
            if any(self.config.pdf_dir.glob(".code-links-*/*.json")):
                raise CancelledError

        checkpoint = _PdfResult.checkpoint

        def write_checkpoint(result, path):
            checkpoint(result, path)
            if interrupt_during_write:
                raise KeyboardInterrupt

        stage = CodeLinksStage(self.prepared, self.raw, self.config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        perform = stage._perform_pdf_io

        def download(task):
            if not isinstance(task, _PdfRequest):
                return perform(task)
            if task.url == second_url and task.state.attempt == 0:
                task.state.attempt = 1
                raise RequestDeferred(time.monotonic() + 0.1)
            return _pdf("primary")

        with (patch.object(stage, "_perform_pdf_io", side_effect=download),
              patch.object(_PdfResult, "checkpoint", write_checkpoint),
              self.assertRaises(KeyboardInterrupt if interrupt_during_write else CancelledError)):
            stage.run()

        [links] = self.prepared.get_models("repo_links", ["W1"], RepoLink)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/primary"])
        self.assertEqual(list(self.config.pdf_dir.glob(".code-links-*")), [])

        stage = CodeLinksStage(self.prepared, self.raw, self.config)
        requested = []

        def resume(url):
            requested.append(url)
            return _pdf("secondary")

        with self.stub_downloads(stage, resume):
            self.assertEqual(stage.run()["publications"], 1)
        self.assertEqual(requested, [second_url])
        [links] = self.prepared.get_models("repo_links", ["W1"], RepoLink)
        self.assertCountEqual([link.url for link in links.links], [
            "https://github.com/org/primary", "https://github.com/org/secondary",
        ])

    def test_cancellation_after_first_primary_pdf_leaves_second_retryable(self):
        first = PublicationSourceRecord(source="openalex", source_id="W1", type="article",
                                        pdf_urls=[self.url + "/primary-before-cancel"])
        second = PublicationSourceRecord(source="openalex", source_id="W2", type="preprint",
                                         pdf_urls=[self.url + "/held-second-source"])
        pub = build_publication("W1", [first, second])
        pub.processing["code_links"] = ProcessingState(status=ProcessingStatus.COMPLETED)
        pub.full_text = "Earlier complete text"
        self.prepared.upsert_models("publications", [pub])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id=pub.id, links=[CodeLink(
            url="https://github.com/org/prior-second",
            occurrences=[LinkOccurrence(pdf_id=second.key, page_number=1)],
        )])])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(second.key, b"corrupt PDF")

        def progress(*_args):
            if self.server.held.is_set():
                raise CancelledError

        stage = CodeLinksStage(self.prepared, self.raw, self.config, on_progress=progress, force=True)
        stage.REPORT_SECONDS = 0
        with patch.object(self.server, "pdf", _pdf("first")), self.assertRaises(CancelledError):
            stage.run()
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertCountEqual([link.url for link in row.links], [
            "https://github.com/org/first", "https://github.com/org/prior-second",
        ])
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(saved.full_text, pub.full_text)
        self.assertTrue(store.exists(first.key))

        self.server.release.set()
        with patch.object(self.server, "pdf", _pdf("second")):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertCountEqual([link.url for link in row.links], [
            "https://github.com/org/first", "https://github.com/org/second",
        ])
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(self.server.counts["/primary-before-cancel"], 1)
        self.assertEqual(self.server.counts["/held-second-source"], 2)

    def test_pdf_save_preserves_edits_from_another_group(self):
        pub = Publication(id="W1", title="Paper", pdf_urls=[self.url + "/pdf-concurrent-edit"])
        current = PreparedStore(self.db, "other")
        for store in (self.prepared, current):
            store.upsert_models("publications", [pub])
            store.upsert_models("repo_links", [RepoLink(publication_id=pub.id)])
        manual = CodeLink(url="https://github.com/org/manual", is_relevant=True)
        stage = CodeLinksStage(self.prepared, self.raw, config=self.config, force=True)
        save = stage._save_pdf

        def edit_and_save(task):
            current.modify_model("publications", pub.id, Publication, lambda row: setattr(row, "journal", "New journal"))
            current.modify_model("repo_links", pub.id, RepoLink, lambda row: row.links.append(manual))
            save(task)

        with patch.object(stage, "_save_pdf", side_effect=edit_and_save):
            self.assertEqual(stage.run()["publications"], 1)

        saved = next(self.prepared.get_models("publications", [pub.id], Publication))
        self.assertEqual(saved.journal, "New journal")
        self.assertIn("github.com/org/repo", saved.full_text)
        [row] = self.prepared.get_models("repo_links", [pub.id], RepoLink)
        self.assertCountEqual([link.url for link in row.links], [manual.url, "https://github.com/org/repo"])

    def test_stop_between_primary_and_arxiv_keeps_primary_evidence_for_resume(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="Journal article", pdf_urls=[self.url + "/between-sources"],
                        arxiv_sources=[ArxivSource(url=arxiv_url)]),
        ])
        writing, release = threading.Event(), threading.Event()

        def progress(*_args):
            if writing.is_set():
                release.set()
                raise RuntimeError("stop requested")

        stage = CodeLinksStage(self.prepared, self.raw, config=self.config, on_progress=progress)
        stage.REPORT_SECONDS = 0
        save = stage._save_pdf

        def finish_cache_write(task):
            writing.set()
            self.assertTrue(release.wait(timeout=2))
            save(task)

        with (patch.object(stage, "_save_pdf", side_effect=finish_cache_write),
              self.assertRaisesRegex(RuntimeError, "stop requested")):
            stage.run()

        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(pub.arxiv_sources[0].state.status, ProcessingStatus.NOT_STARTED)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([item.pdf_id for item in row.links[0].occurrences], ["W1"])

        stage = CodeLinksStage(self.prepared, self.raw, config=self.config)
        network = stage._perform_pdf_io

        def resume_io(task):
            if isinstance(task, _PdfRequest):
                self.assertEqual(task.url, arxiv_url)
                return self.server.pdf, arxiv_url
            return network(task)

        with (patch.object(stage, "_perform_pdf_io", side_effect=resume_io),
              patch("pauk.pipeline.stages.code_links._extract_pdf", wraps=_extract_pdf) as parse):
            self.assertEqual(stage.run()["publications"], 1)
        parse.assert_called_once()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.arxiv_sources[0].state.status, ProcessingStatus.COMPLETED)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([item.pdf_id for item in row.links[0].occurrences], ["W1", arxiv_url])

    def test_cancellation_with_blank_arxiv_pdf_leaves_crawler_fallback_for_resume(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        other_url = "https://arxiv.org/pdf/2601.00002"
        crawler = self.url + "/api"
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": crawler}))
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="Paper", doi="10.1/test",
            arxiv_sources=[ArxivSource(url=arxiv_url), ArxivSource(url=other_url)],
        )])
        with pymupdf.open() as document:
            document.new_page()
            blank = document.tobytes()
        written = threading.Event()

        def stop_after_arxiv_cache(*_args):
            if written.is_set():
                raise RuntimeError("stop requested")

        stage = CodeLinksStage(self.prepared, self.raw, config, on_progress=stop_after_arxiv_cache)
        stage.REPORT_SECONDS = 0
        perform = stage._perform_pdf_io

        def first_run(task):
            if isinstance(task, _PdfRequest):
                self.assertEqual(task.url, arxiv_url)
                return blank, arxiv_url
            result = perform(task)
            written.set()
            return result

        with (patch.object(stage, "_perform_pdf_io", side_effect=first_run),
              self.assertRaisesRegex(RuntimeError, "stop requested")):
            stage.run()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertNotIn("code_links", pub.processing)
        self.assertEqual(pub.arxiv_sources[0].state.status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertEqual(pub.arxiv_sources[1].state.status, ProcessingStatus.NOT_STARTED)

        stage = CodeLinksStage(self.prepared, self.raw, config)
        perform = stage._perform_pdf_io

        def resume(task):
            if isinstance(task, _PdfRequest) and task.url == other_url:
                raise HttpRequestError("GET", task.url, status_code=404)
            return perform(task)

        with patch.object(stage, "_perform_pdf_io", side_effect=resume):
            stage.run()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(self.server.counts["/api/download"], 1)

    def test_retired_primary_text_does_not_skip_the_crawler_after_a_blank_preprint(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": self.url + "/api"}))
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="Paper", doi="10.1/test", pdf_urls=[self.url + "/old-paper"],
            arxiv_sources=[ArxivSource(url=arxiv_url)],
        )])
        with pymupdf.open() as document:
            document.new_page()
            blank = document.tobytes()
        stage = CodeLinksStage(self.prepared, self.raw, config)
        perform = stage._perform_pdf_io

        def network(task):
            if isinstance(task, _PdfRequest) and task.url == arxiv_url:
                return blank, arxiv_url
            return perform(task)

        with patch.object(stage, "_perform_pdf_io", side_effect=network):
            stage.run()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertIn("github.com/org/repo", pub.full_text)
        self.assertEqual(pub.arxiv_sources[0].state.status, ProcessingStatus.COMPLETED_EMPTY)

        pub.pdf_urls.clear()
        pub.processing.pop("code_links")
        self.prepared.upsert_models("publications", [pub])
        with patch.object(self.server, "pdf", _pdf("crawler")):
            CodeLinksStage(self.prepared, self.raw, config).run()
        self.assertEqual(self.server.counts["/api/download"], 1)
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertIn("github.com/org/crawler", pub.full_text)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/crawler"])

    def test_preprint_does_not_hide_failure_to_restore_previous_primary_evidence(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        primary_url = self.url + "/recover-existing-primary"
        pub = Publication(id="W1", title="Paper", pdf_urls=[primary_url],
                          arxiv_sources=[ArxivSource(url=arxiv_url)])
        self.prepared.upsert_models("publications", [pub])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save("W1", _pdf("old-primary"))
        store.save_source(arxiv_url, _pdf("preprint"))
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        Path(store.cache_identity("W1")).unlink()

        stage = CodeLinksStage(self.prepared, self.raw, self.config, force=True)
        perform = stage._perform_pdf_io

        def unavailable(task):
            if isinstance(task, _PdfRequest) and task.url == primary_url:
                raise HttpRequestError("GET", primary_url, status_code=503)
            return perform(task)

        with patch.object(stage, "_perform_pdf_io", side_effect=unavailable):
            stage.run()
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.arxiv_sources[0].state.status, ProcessingStatus.COMPLETED)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.FAILED)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual({link.url.rsplit("/", 1)[-1] for link in row.links}, {"old-primary", "preprint"})

        with patch.object(self.server, "pdf", _pdf("restored-primary")):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
        [saved] = self.prepared.read_models("publications", Publication)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual({link.url.rsplit("/", 1)[-1] for link in row.links}, {"restored-primary", "preprint"})

    def test_partial_crawler_recovery_leaves_the_other_primary_pdf_retryable(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        article = PublicationSourceRecord(source="openalex", source_id="W1", type="article",
                                          doi="10.1/first", pdf_urls=[self.url + "/first"])
        version = PublicationSourceRecord(source="openalex", source_id="W2", type="preprint",
                                          doi="10.1/second", pdf_urls=[self.url + "/second"])
        publication = build_publication("W1", [article, version])
        publication.arxiv_sources = [ArxivSource(url=arxiv_url)]
        self.prepared.upsert_models("publications", [publication])
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": self.url + "/api"}))
        store = PdfStore(self.db, config.pdf_dir)
        store.save(article.key, _pdf("old-first"))
        store.save(version.key, _pdf("old-second"))
        with pymupdf.open() as document:
            document.new_page()
            store.save_source(arxiv_url, document.tobytes())
        CodeLinksStage(self.prepared, self.raw, config).run()
        for key in (article.key, version.key):
            Path(store.cache_identity(key)).unlink()
        self.prepared.modify_model("publications", publication.id, Publication,
                                   lambda row: setattr(row, "full_text", None))

        calls = []

        def reprocess(*, second_available, force=False):
            stage = CodeLinksStage(self.prepared, self.raw, config, force=force)
            perform = stage._perform_pdf_io

            def download(task):
                if isinstance(task, _PdfRequest):
                    request = urlsplit(task.url)
                    if request.path in {"/first", "/second"}:
                        calls.append(request.path)
                        raise HttpRequestError("GET", task.url, status_code=403 if request.path == "/first" else 503)
                    if request.path == "/api/download":
                        doi, = parse_qs(request.query)["url"]
                        calls.append(doi)
                        if doi == article.doi:
                            return _pdf("new-first")
                        if second_available:
                            return _pdf("new-second")
                        raise HttpRequestError("GET", task.url, status_code=503)
                return perform(task)

            with patch.object(stage, "_perform_pdf_io", side_effect=download):
                return stage.run()

        def links():
            row, = self.prepared.read_models("repo_links", RepoLink)
            return {occ.pdf_id: link.url.rsplit("/", 1)[-1] for link in row.links for occ in link.occurrences}

        reprocess(second_available=False, force=True)
        saved, = self.prepared.read_models("publications", Publication)
        state = saved.processing["code_links"]
        self.assertEqual(state.status, ProcessingStatus.FAILED)
        self.assertIn(version.key, state.error or "")
        self.assertNotIn(article.key, state.error or "")
        self.assertEqual(links(), {article.key: "new-first", version.key: "old-second"})

        calls.clear()
        self.assertEqual(reprocess(second_available=True)["publications"], 1)
        self.assertEqual(calls, ["/second", version.doi])
        saved, = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(links(), {article.key: "new-first", version.key: "new-second"})

    def test_retired_primary_text_is_rebuilt_from_a_readable_cached_preprint(self):
        arxiv_url = "https://arxiv.org/pdf/2601.00001"
        doi = "10.1/test"
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": self.url + "/api"}))
        store = PdfStore(self.db, config.pdf_dir)
        store.save("W1", self.server.pdf, inputs_key=pdf_inputs_key([self.url + "/old-paper"], doi))
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), "Current preprint text")
            store.save_source(arxiv_url, document.tobytes())
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="Paper", doi=doi, full_text="Old primary text",
            arxiv_sources=[ArxivSource(url=arxiv_url, state=ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY))],
        )])
        CodeLinksStage(self.prepared, self.raw, config).run()
        self.assertEqual(self.server.counts, {})
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.full_text.strip(), "Current preprint text")

    def test_pdf_result_with_old_sources_does_not_replace_new_publication_inputs(self):
        pub = Publication(id="W1", title="Paper", pdf_urls=[self.url + "/pdf-old-source"])
        self.prepared.upsert_models("publications", [pub])
        stage = CodeLinksStage(self.prepared, self.raw, config=self.config)
        new_url = self.url + "/pdf-new-source"
        network = stage._perform_pdf_io

        def download_and_edit(task):
            data = network(task)
            if isinstance(task, _PdfRequest):
                self.prepared.modify_model("publications", pub.id, Publication,
                                           lambda row: setattr(row, "pdf_urls", [new_url]))
            return data

        with patch.object(stage, "_perform_pdf_io", side_effect=download_and_edit):
            self.assertEqual(stage.run()["publications"], 0)
        self.assertFalse(PdfStore(self.db, self.config.pdf_dir).exists(pub.id))
        saved = next(self.prepared.get_models("publications", [pub.id], Publication))
        self.assertEqual(saved.pdf_urls, [new_url])
        self.assertNotIn("code_links", saved.processing)
        self.assertEqual(stage.run()["publications"], 1)
        self.assertEqual(self.server.counts["/pdf-new-source"], 1)

    def test_source_edit_between_mongo_writes_rejects_the_provisional_links(self):
        old_url = self.url + "/pdf-old-source"
        new_url = self.url + "/pdf-new-source"
        pub = Publication(id="W1", title="Paper", pdf_urls=[old_url])
        other = PreparedStore(self.db, "other")
        for prepared in (self.prepared, other):
            prepared.upsert_models("publications", [pub])
        insert = self.db.repo_links.insert_one

        def edit_source_then_insert(row):
            other.modify_model("publications", pub.id, Publication,
                               lambda current: setattr(current, "pdf_urls", [new_url]))
            return insert(row)

        with patch.object(self.db.repo_links, "insert_one", side_effect=edit_source_then_insert):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
        self.assertIsNone(self.db.repo_links.find_one({"_id": pub.id}))
        with patch.object(self.server, "pdf", _pdf("new")):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/new"])
        self.assertEqual(self.server.counts["/pdf-new-source"], 1)

    def test_pdf_cached_during_source_edit_is_not_reused_on_the_next_run(self):
        pub = Publication(id="W1", title="Paper", pdf_urls=[self.url + "/pdf-old-source"])
        self.prepared.upsert_models("publications", [pub])
        stage = CodeLinksStage(self.prepared, self.raw, config=self.config)
        new_url = self.url + "/pdf-new-source"
        save_pdf = stage._save_pdf

        def save_and_edit(task):
            save_pdf(task)
            self.prepared.modify_model("publications", pub.id, Publication,
                                       lambda row: setattr(row, "pdf_urls", [new_url]))

        with patch.object(stage, "_save_pdf", side_effect=save_and_edit):
            self.assertEqual(stage.run()["publications"], 0)
        self.assertEqual(PdfStore(self.db, self.config.pdf_dir).read(pub.id), self.server.pdf)
        self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), [])

        with patch.object(self.server, "pdf", _pdf("new")):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config=self.config).run()["publications"], 1)
        self.assertEqual(self.server.counts["/pdf-new-source"], 1)
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/new"])

    def test_legacy_pdf_is_reused_until_its_source_changes(self):
        record = PublicationSourceRecord(source="openalex", source_id="W1", title="Original",
                                         pdf_urls=[self.url + "/legacy-old-source"])
        pub = build_publication("W1", [record])
        self.prepared.upsert_models("publications", [pub])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(pub.id, _pdf("old"))

        record = record.model_copy(update={"title": "Updated title"})
        self.prepared.upsert_models("publications", [build_publication(pub.id, [record], pub)])
        stage = CodeLinksStage(self.prepared, self.raw, self.config)
        self.assertEqual(stage.run()["publications"], 1)
        self.assertEqual(self.server.counts, {})
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/old"])

        [pub] = self.prepared.read_models("publications", Publication)
        record = record.model_copy(update={"pdf_urls": [self.url + "/legacy-new-source"]})
        self.prepared.upsert_models("publications", [build_publication(pub.id, [record], pub)])
        with patch.object(self.server, "pdf", _pdf("new")):
            self.assertEqual(stage.run()["publications"], 1)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/new"])
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(self.server.counts, {"/legacy-new-source": 1})

    def test_updating_one_source_keeps_other_pdf_versions_cached(self):
        old_url = self.url + "/pdf-old-source"
        new_url = self.url + "/pdf-new-source"
        other_url = self.url + "/pdf-other-source"
        pub = Publication(
            id="W1", title="Paper", schema_version=2, source_keys=["openalex:W1", "openalex:W2"],
            source_records=[
                {"source": "openalex", "source_id": "W1", "pdf_urls": [old_url]},
                {"source": "openalex", "source_id": "W2", "pdf_urls": [other_url]},
            ],
        )
        self.prepared.upsert_models("publications", [pub])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save("openalex:W1", _pdf("old"), inputs_key=pdf_inputs_key([old_url], None))
        store.save("openalex:W2", _pdf("other"), inputs_key=pdf_inputs_key([other_url], None))
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, config=self.config).run()["publications"], 1)
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual({link.url for link in links.links}, {"https://github.com/org/old", "https://github.com/org/other"})

        def edit(row):
            row.source_records[0].pdf_urls = [new_url]
            row.processing.pop("code_links")

        self.prepared.modify_model("publications", pub.id, Publication, edit)
        with patch.object(self.server, "pdf", _pdf("new")):
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config=self.config).run()["publications"], 1)
        self.assertEqual(self.server.counts, {"/pdf-new-source": 1})
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual({link.url for link in links.links}, {"https://github.com/org/new", "https://github.com/org/other"})

    def test_source_replacement_and_removal_retire_old_evidence_across_cache_migration(self):
        old_url = self.url + "/pdf-old-source"
        new_url = self.url + "/pdf-new-source"
        self.prepared.upsert_models("publications", [Publication(id="W1", title="Paper", pdf_urls=[old_url])])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        self.db.pdfs.insert_one({"_id": "openalex:W1", "filename": "W1.pdf"})
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="Paper", schema_version=2, pdf_urls=[new_url], source_keys=["openalex:W1"],
            source_records=[{"source": "openalex", "source_id": "W1", "pdf_urls": [new_url]}],
        )])
        with patch.object(self.server, "pdf", _pdf("new")):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/new"])
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)

        pub.pdf_urls.clear()
        pub.source_records[0].pdf_urls.clear()
        pub.processing.pop("code_links")
        self.prepared.upsert_models("publications", [pub])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        [row] = self.prepared.read_models("repo_links", RepoLink)
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(row.links, [])
        self.assertIsNone(pub.full_text)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertEqual(self.server.counts, {"/pdf-old-source": 1, "/pdf-new-source": 1})

    def test_interrupted_forced_replacement_is_reprocessed_without_force(self):
        complete = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=2)
        self.prepared.write_models("publications", [Publication(
            id="W1", title="paper", abstract="https://github.com/org/new", _processing={
                "code_links": complete, "link_relevance": complete,
            },
        )])
        self.prepared.write_models("repo_links", [RepoLink(
            publication_id="W1", links=[CodeLink(url="https://github.com/org/old", host="github.com")],
        )])
        update = self.db.publications.update_one

        def interrupted(query, fields, **options):
            state = fields.get("$set", {}).get("_processing", {}).get("code_links", {})
            if state.get("status") == ProcessingStatus.COMPLETED:
                raise RuntimeError("save interrupted")
            return update(query, fields, **options)

        with (patch.object(self.db.publications, "update_one", side_effect=interrupted),
              self.assertRaisesRegex(RuntimeError, "save interrupted")):
            CodeLinksStage(self.prepared, self.raw, config=self.config, force=True).run()
        self.assertEqual(next(self.prepared.read_models("repo_links", RepoLink)).links[0].url, "https://github.com/org/new")
        saved = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(saved.processing["link_relevance"], ProcessingState(attempts=complete.attempts))
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, config=self.config).run()["publications"], 1)
        self.assertEqual(next(self.prepared.read_models("publications", Publication)).processing["code_links"].attempts, 3)

    def test_html_falls_back_without_poisoning_cache_and_cached_pdf_avoids_the_network(self):
        self.prepared.write_models("publications", [Publication(
            id="W1", title="paper", pdf_urls=[self.url + "/html", self.url + "/chunked-gzip"])])
        stage = CodeLinksStage(self.prepared, self.raw, config=self.config)
        stage.run()
        self.assertEqual(PdfStore(self.db, self.config.pdf_dir).read("W1"), self.server.pdf)
        calls = dict(self.server.counts)
        CodeLinksStage(self.prepared, self.raw, config=self.config, force=True).run()
        self.assertEqual(dict(self.server.counts), calls)

    def test_crawler_is_probed_once_and_used_after_all_direct_sources_fail(self):
        self.prepared.write_models("publications", [
            Publication(id="W1", title="paper", doi="https://doi.org/10.1/test",
                        pdf_urls=[self.url + "/refused", self.url + "/html"]),
            Publication(id="W2", title="without direct sources", doi="https://doi.org/10.2/test"),
        ])
        config = Settings(**(self.config.__dict__ | {"pdf_crawler_url": self.url + "/api"}))
        CodeLinksStage(self.prepared, self.raw, config=config).run()
        self.assertEqual(self.server.counts["/api/health"], 1)
        self.assertEqual(self.server.counts["/api/download"], 2)
        for publication in self.prepared.read_models("publications", Publication):
            self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
            self.assertEqual(PdfStore(self.db, config.pdf_dir).read(publication.id), self.server.pdf)

    def test_cached_versions_are_isolated_between_parallel_publications(self):
        self.config.pdf_dir.mkdir(parents=True)
        for identifier in ("W3", "W4"):
            (self.config.pdf_dir / f"{identifier}.pdf").write_bytes(self.server.pdf)
        self.prepared.write_models("publications", [
            Publication(id="W1", title="first", merged_ids=["W3"]),
            Publication(id="W2", title="second", merged_ids=["W4"]),
        ])
        CodeLinksStage(self.prepared, self.raw, config=self.config).run()
        for publication in self.prepared.read_models("publications", Publication):
            self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        links = {row.publication_id: row for row in self.prepared.read_models("repo_links", RepoLink)}
        for pub_id, pdf_id in (("W1", "W3"), ("W2", "W4")):
            self.assertEqual({occ.pdf_id for link in links[pub_id].links for occ in link.occurrences}, {pdf_id})
        self.assertFalse(self.server.counts)


class _LocalTunnel(StreamRequestHandler):
    def handle(self):
        if not self.rfile.readline().startswith(b"CONNECT "):
            return
        while self.rfile.readline() not in (b"\r\n", b""):
            pass
        if self.server.drip_connect:
            with suppress(OSError):
                for byte in b"HTTP/1.1 200 Connection established\r\n\r\n":
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.03)
            return
        with socket.create_connection(self.server.destination, timeout=2) as upstream:
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.wfile.flush()
            sender = threading.Thread(target=self._copy, args=(self.connection, upstream), daemon=True)
            sender.start()
            self._copy(upstream, self.connection)
            sender.join(timeout=2)

    @staticmethod
    def _copy(source, target):
        with suppress(OSError):
            while chunk := source.recv(8192):
                target.sendall(chunk)
            target.shutdown(socket.SHUT_WR)


class HttpsPdfTest(LocalPdfTest):
    secure = True

    def use_https_proxy(self, *, secure=True, drip_connect=False):
        proxy = self.enterContext(ThreadingTCPServer(("127.0.0.1", 0), _LocalTunnel))
        proxy.daemon_threads = True
        proxy.destination = self.server.server_address
        proxy.drip_connect = drip_connect
        if secure:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.cert, self.cert.with_name("key.pem"))
            proxy.socket = context.wrap_socket(proxy.socket, server_side=True)
        background = threading.Thread(target=proxy.serve_forever, daemon=True)
        background.start()
        self.addCleanup(background.join)
        self.addCleanup(proxy.shutdown)
        self.client.session.trust_env = False
        scheme = "https" if secure else "http"
        self.client.session.proxies = {"https": f"{scheme}://127.0.0.1:{proxy.server_address[1]}"}

    def test_deadline_interrupts_slow_connect_response(self):
        for secure in (False, True):
            with self.subTest(secure=secure):
                self.use_https_proxy(secure=secure, drip_connect=True)
                started = time.monotonic()
                with self.assertRaisesRegex(HttpRequestError, "download deadline exceeded"):
                    self.fetch("/pdf", timeout=1, deadline=0.2)
                self.assertLess(time.monotonic() - started, 0.65)
                self.assertFalse(self.client._active_reads)

    def test_deadline_interrupts_https_headers_through_https_proxy(self):
        self.use_https_proxy()
        started = time.monotonic()
        with self.assertRaisesRegex(HttpRequestError, "download deadline exceeded"):
            self.fetch("/headers-drip", timeout=1, deadline=0.2)
        self.assertLess(time.monotonic() - started, 0.65)
        self.assertEqual(self.fetch("/pdf"), self.server.pdf)

    def test_cancellation_interrupts_https_body_through_https_proxy(self):
        self.use_https_proxy()
        reading_body = threading.Event()
        read = self.client._read_body

        def read_body(response):
            reading_body.set()
            return read(response)

        with patch.object(self.client, "_read_body", side_effect=read_body), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.fetch, "/held", timeout=2, deadline=2)
            try:
                self.assertTrue(reading_body.wait(timeout=1))
                self.client.cancel()
                with self.assertRaises(CancelledError):
                    future.result(timeout=0.8)
            finally:
                self.server.release.set()

    def test_deadline_interrupts_https_headers_and_bodies(self):
        for path in ("/headers-drip", "/drip", "/drip?close=1"):
            with self.subTest(path=path):
                started = time.monotonic()
                with self.assertRaisesRegex(HttpRequestError, "download deadline exceeded"):
                    self.fetch(path, timeout=1, deadline=0.15)
                self.assertLess(time.monotonic() - started, 0.65)
                self.assertFalse(self.client._active_reads)
                self.assertEqual(self.fetch("/pdf"), self.server.pdf)

    def test_cancellation_interrupts_header_reads_before_the_socket_timeout(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.fetch, "/headers-drip", timeout=2, deadline=2)
            until = time.monotonic() + 1
            while not self.server.counts["/headers-drip"] and time.monotonic() < until:
                time.sleep(0.005)
            self.assertTrue(self.server.counts["/headers-drip"])
            self.client.cancel()
            with self.assertRaises(CancelledError):
                future.result(timeout=0.8)


class PdfParameterTest(unittest.TestCase):
    def test_invalid_stream_parameters_are_rejected_before_a_request(self):
        cases = (
            ("deadline", (0, -1, True, float("nan"), float("inf"))),
            ("max_wait", (-1, True, float("nan"), float("inf"))),
            ("retries", (-1, True, 0.5)),
        )
        client = _client(1)
        self.addCleanup(client.close)
        with patch.object(client, "_request") as request:
            for name, values in cases:
                for value in values:
                    with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                        client.get_bytes("https://pdf.invalid/file", **({"deadline": 1} | {name: value}))
            request.assert_not_called()


class PdfSettingsTest(unittest.TestCase):
    def test_pdf_retry_limit_is_configurable_including_zero_and_three(self):
        for retries in (0, 1, 2, 3):
            with self.subTest(retries=retries):
                self.assertEqual(Settings(pdf_retries=retries).pdf_retries, retries)

    def test_invalid_pdf_limits_fail_before_a_stage_starts(self):
        for name in ("code_links_concurrency", "pdf_host_concurrency", "pdf_connect_timeout",
                     "pdf_read_timeout", "pdf_download_deadline"):
            for value in (0, -1, True):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    Settings(**{name: value})
        for name in ("pdf_connect_timeout", "pdf_read_timeout", "pdf_download_deadline", "pdf_max_retry_wait"):
            for value in (float("nan"), float("inf")):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    Settings(**{name: value})
        self.assertEqual(Settings(pdf_retries=0, pdf_max_retry_wait=0).pdf_retries, 0)
