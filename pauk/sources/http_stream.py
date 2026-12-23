"""Expose the socket while urllib3 reads proxy and origin headers."""

import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from functools import cache
from socket import SHUT_RDWR, close, socket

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
    if sys.platform == "win32":
        # Winsock select can keep waiting after shutdown. HTTP readers hold
        # makefile references that defer socket.close() until the read ends.
        handle = sock.detach()
        if handle != -1:
            close(handle)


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
def watch_headers(session: Session, watch: _SocketWatcher) -> Iterator[None]:
    """Watch header reads on the session's default transports, including redirects."""
    for prefix, adapter in tuple(session.adapters.items()):
        if type(adapter) is HTTPAdapter:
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
