import pickle
import select
import socket
import ssl
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import aiohttp
import pytest
import requests
import trustme

from traveltimepy.async_client import AsyncClient
from traveltimepy.client import Client

# On Linux the system trust store is read from SSL_CERT_FILE when it is set.
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux only")


class _EmptyMapInfo(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"maps": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _ConnectProxy(BaseHTTPRequestHandler):
    def do_CONNECT(self) -> None:
        host, port = self.path.rsplit(":", 1)
        with socket.create_connection((host, int(port))) as upstream:
            self.send_response(200)
            self.end_headers()
            peers = {self.connection: upstream, upstream: self.connection}
            while True:
                readable, _, _ = select.select(list(peers), [], [])
                for sock in readable:
                    data = sock.recv(65536)
                    if not data:
                        return
                    peers[sock].sendall(data)

    def log_message(self, *args: object) -> None:
        pass


@contextmanager
def _running(server: ThreadingHTTPServer) -> Iterator[str]:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _https_server(issuer: trustme.CA) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EmptyMapInfo)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    issuer.issue_cert("127.0.0.1").configure_cert(context)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    with _running(server) as host:
        yield host


def _trust(ca: trustme.CA, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_file))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))


@pytest.fixture
def system_trusted_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[str]:
    ca = trustme.CA()
    _trust(ca, monkeypatch, tmp_path)
    with _https_server(ca) as host:
        yield host


@pytest.fixture
def untrusted_host() -> Iterator[str]:
    with _https_server(trustme.CA()) as host:
        yield host


def test_client_trusts_system_certificates(system_trusted_host: str):
    with Client("id", "key", retry_attempts=0, _host=system_trusted_host) as client:
        assert client.map_info() == []


def test_client_trusts_system_certificates_through_a_proxy(
    system_trusted_host: str, monkeypatch: pytest.MonkeyPatch
):
    for name in ("https_proxy", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with _running(ThreadingHTTPServer(("127.0.0.1", 0), _ConnectProxy)) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{proxy}")
        with Client("id", "key", retry_attempts=0, _host=system_trusted_host) as client:
            assert client.map_info() == []


def test_client_trusts_a_system_intermediate_ca(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    intermediate = trustme.CA().create_child_ca()
    _trust(intermediate, monkeypatch, tmp_path)
    with _https_server(intermediate) as host:
        with Client("id", "key", retry_attempts=0, _host=host) as client:
            assert client.map_info() == []


def test_client_still_trusts_system_certificates_after_pickling(
    system_trusted_host: str,
):
    client = Client("id", "key", retry_attempts=0, _host=system_trusted_host)
    with pickle.loads(pickle.dumps(client)) as unpickled:
        assert unpickled.map_info() == []


def test_client_rejects_untrusted_certificates(untrusted_host: str):
    with Client("id", "key", retry_attempts=0, _host=untrusted_host) as client:
        with pytest.raises(requests.exceptions.SSLError):
            client.map_info()


def test_client_without_verification(untrusted_host: str):
    with Client(
        "id", "key", retry_attempts=0, use_ssl=False, _host=untrusted_host
    ) as client:
        assert client.map_info() == []


@pytest.mark.asyncio
async def test_async_client_trusts_system_certificates(system_trusted_host: str):
    async with AsyncClient(
        "id", "key", retry_attempts=0, _host=system_trusted_host
    ) as client:
        assert await client.map_info() == []


@pytest.mark.asyncio
async def test_async_client_rejects_untrusted_certificates(untrusted_host: str):
    async with AsyncClient(
        "id", "key", retry_attempts=0, _host=untrusted_host
    ) as client:
        with pytest.raises(aiohttp.ClientConnectorCertificateError):
            await client.map_info()


@pytest.mark.asyncio
async def test_async_client_without_verification(untrusted_host: str):
    async with AsyncClient(
        "id", "key", retry_attempts=0, use_ssl=False, _host=untrusted_host
    ) as client:
        assert await client.map_info() == []


@pytest.mark.asyncio
async def test_async_client_without_python_default_ca_paths(
    monkeypatch: pytest.MonkeyPatch, async_client: AsyncClient
):
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent")
    async with async_client:
        assert len(await async_client.map_info()) > 0
