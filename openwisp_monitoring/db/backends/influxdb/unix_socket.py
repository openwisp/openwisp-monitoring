import socket
from functools import partial

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool


class UnixSocketConnection(HTTPConnection):
    def __init__(self, *args, socket_path, **kwargs):
        super().__init__(*args, **kwargs)
        self.socket_path = socket_path

    def _new_conn(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # urllib3 uses a sentinel object when no timeout is configured
            if isinstance(self.timeout, (int, float)):
                sock.settimeout(self.timeout)
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        return sock


class UnixSocketConnectionPool(HTTPConnectionPool):
    ConnectionCls = UnixSocketConnection


class UnixSocketAdapter(HTTPAdapter):
    """Sends every HTTP request of a ``requests`` session to a unix socket."""

    def __init__(self, socket_path, **kwargs):
        self.socket_path = socket_path
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        # Only the pool class changes: requests keeps managing the pools
        # (size, reuse after close()) in the same way on every version.
        self.poolmanager.pool_classes_by_scheme = {
            "http": partial(UnixSocketConnectionPool, socket_path=self.socket_path)
        }

    def send(
        self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
    ):
        # With a proxy (e.g. from HTTP_PROXY) requests uses a proxy manager
        # instead of the pool manager above, so the request would not go
        # through the socket. The socket is local, it never needs a proxy.
        return super().send(request, stream, timeout, verify, cert, proxies=None)
