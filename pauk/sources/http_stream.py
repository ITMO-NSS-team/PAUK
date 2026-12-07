"""Expose the socket while urllib3 reads proxy and origin headers."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from functools import cache
from socket import SHUT_RDWR, socket

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.ssltransport import SSLTransport

SocketTransport = socket | SSLTransport
_SocketWatcher = Callable[[SocketTransport], AbstractContextManager[None]]
_watch_socket: ContextVar[_SocketWatcher | None] = ContextVar(
    "watch_response_socket", default=None,
)


def shutdown_socket(transport: SocketTransport) -> None:
    """Interrupt a read on the socket underlying a direct or proxied TLS connection."""
    sock = transport.socket if isinstance(transport, SSLTransport) else transport
    sock.shutdown(SHUT_RDWR)


class _WatchedConnection:
    def _watch_connection(self):
        watch = _watch_socket.get()
        return watch(self.sock) if watch is not None and self.sock is not None else nullcontext()

    def _tunnel(self):
        with self._watch_connection():
            return super()._tunnel()

    def getresponse(self):
        with self._watch_connection():
            return super().getresponse()


@cache
def _connection_class(original: type) -> type:
    class WatchedConnection(_WatchedConnection, original):
        pass

    return WatchedConnection


class _StreamingAdapter(HTTPAdapter):
    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        pool = super().get_connection_with_tls_context(request, verify, proxies=proxies, cert=cert)
        if not issubclass(pool.ConnectionCls, _WatchedConnection):
            pool.ConnectionCls = _connection_class(pool.ConnectionCls)
        return pool


@contextmanager
def watch_headers(session: Session, url: str, watch: _SocketWatcher) -> Iterator[None]:
    """Use the socket watcher with the default Requests transport during this send."""
    adapter = session.get_adapter(url)
    if type(adapter) is HTTPAdapter:
        prefix = next(key for key in session.adapters if url.lower().startswith(key.lower()))
        session.mount(prefix, _StreamingAdapter(
            pool_connections=adapter._pool_connections,
            pool_maxsize=adapter._pool_maxsize,
            pool_block=adapter._pool_block,
            max_retries=adapter.max_retries,
        ))
        adapter.close()
    token = _watch_socket.set(watch)
    try:
        yield
    finally:
        _watch_socket.reset(token)
