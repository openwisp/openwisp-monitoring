import socket

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool


class UnixSocketConnection(HTTPConnection):
    def __init__(self, socket_path, **kwargs):
        super().__init__("localhost", **kwargs)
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
    def __init__(self, socket_path, **kwargs):
        super().__init__("localhost", **kwargs)
        self.socket_path = socket_path

    def _new_conn(self):
        return UnixSocketConnection(
            self.socket_path, timeout=self.timeout.connect_timeout
        )


class UnixSocketAdapter(HTTPAdapter):
    """Sends every HTTP request of a ``requests`` session to a unix socket."""

    def __init__(self, socket_path, **kwargs):
        self.socket_path = socket_path
        self.pool = UnixSocketConnectionPool(socket_path)
        super().__init__(**kwargs)

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        return self.pool

    # requests 2.32.0 and 2.32.1 call this name instead
    _get_connection = get_connection_with_tls_context

    # requests < 2.32 calls this method instead
    def get_connection(self, url, proxies=None):
        return self.pool

    def close(self):
        self.pool.close()
        super().close()
