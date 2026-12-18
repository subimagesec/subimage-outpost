import base64
import gzip
import logging
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import trustme
import uvicorn
from fastapi.testclient import TestClient

# Built at run time so the test file holds no literal credential header, which
# secret scanners flag even when the value is a placeholder.
CALLER_BASIC_AUTH = "Basic " + base64.b64encode(b"caller:placeholder").decode()


def load_proxy(
    monkeypatch,
    token_path: Path | None = None,
    token: str | None = None,
    env: dict[str, str] | None = None,
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("PROXY_TARGET", "https://kubernetes.default.svc")
    monkeypatch.delenv("BEARER_TOKEN", raising=False)
    monkeypatch.delenv("BEARER_TOKEN_PATH", raising=False)
    monkeypatch.delenv("CA_BUNDLE", raising=False)
    monkeypatch.delenv("VERIFY_TLS", raising=False)
    # NAME and TENANT_ID feed the outpost identity in upstream-failure bodies,
    # and NAME is generic enough to leak in from a developer's shell.
    monkeypatch.delenv("NAME", raising=False)
    monkeypatch.delenv("TENANT_ID", raising=False)
    monkeypatch.delenv("PROXY_CONNECT_TIMEOUT", raising=False)
    monkeypatch.delenv("PROXY_READ_TIMEOUT", raising=False)
    # The proxy's httpx client honors these, and every upstream here is loopback.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)

    if token is not None:
        monkeypatch.setenv("BEARER_TOKEN", token)
    if token_path is not None:
        monkeypatch.setenv("BEARER_TOKEN_PATH", str(token_path))
    # Applied last so a test can set vars the isolation block above clears.
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)

    sys.modules.pop("proxy", None)
    import proxy

    return proxy


def test_file_backed_bearer_token_is_reloaded(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("first-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    assert proxy.get_bearer_token() == "first-token"

    token_path.write_text("rotated-token")

    assert proxy.get_bearer_token() == "rotated-token"


def test_static_bearer_token_takes_precedence(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("file-token")

    proxy = load_proxy(
        monkeypatch,
        token_path=token_path,
        token="static-token",
    )

    assert proxy.get_bearer_token() == "static-token"

    token_path.write_text("rotated-token")

    assert proxy.get_bearer_token() == "static-token"


def test_missing_bearer_token_file_returns_none(monkeypatch, tmp_path):
    proxy = load_proxy(monkeypatch, token_path=tmp_path / "missing-token")

    assert proxy.get_bearer_token() is None


def test_file_backed_bearer_token_can_appear_after_startup(monkeypatch, tmp_path):
    token_path = tmp_path / "late-token"

    proxy = load_proxy(monkeypatch, token_path=token_path)

    assert proxy.get_bearer_token() is None

    token_path.write_text("late-token")

    assert proxy.get_bearer_token() == "late-token"


def test_empty_bearer_token_file_returns_none(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("first-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    assert proxy.get_bearer_token() == "first-token"

    token_path.write_text("")

    assert proxy.get_bearer_token() is None


def test_bearer_token_read_error_uses_cached_token(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("first-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    assert proxy.get_bearer_token() == "first-token"

    token_path.write_text("rotated-token")

    def raise_permission_error(self, *args, **kwargs):
        raise PermissionError("cannot read token")

    monkeypatch.setattr(
        type(proxy.BEARER_TOKEN_PATH), "read_text", raise_permission_error
    )

    assert proxy.get_bearer_token() == "first-token"


def test_build_proxy_headers_uses_rotated_file_backed_token(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("first-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    assert proxy.build_proxy_headers({})["Authorization"] == "Bearer first-token"

    token_path.write_text("rotated-token")

    assert proxy.build_proxy_headers({})["Authorization"] == "Bearer rotated-token"


def test_build_proxy_headers_preserves_existing_authorization(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("file-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    headers = proxy.build_proxy_headers({"Authorization": "Bearer caller-token"})

    assert headers["Authorization"] == "Bearer caller-token"


def test_build_proxy_headers_preserves_lowercase_authorization(monkeypatch, tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("file-token")

    proxy = load_proxy(monkeypatch, token_path=token_path)

    headers = proxy.build_proxy_headers({"authorization": "Bearer caller-token"})

    assert headers["authorization"] == "Bearer caller-token"
    assert "Authorization" not in headers


def test_version_endpoint(monkeypatch):
    monkeypatch.setenv("OUTPOST_VERSION", "9.9.9")

    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    response = client.get("/_internal/version")

    assert response.status_code == 200
    assert response.json() == {"version": "9.9.9"}


def test_logs_pagination(monkeypatch, tmp_path):
    log_file = tmp_path / "outpost.log"
    log_file.write_text("".join(f"line {i}\n" for i in range(10)))
    monkeypatch.setenv("OUTPOST_LOG_FILE", str(log_file))

    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    # Default offset returns the tail (last `count` lines).
    tail = client.get("/_internal/logs", params={"count": 3}).json()
    assert tail == {
        "total": 10,
        "offset": 7,
        "count": 3,
        "lines": ["line 7", "line 8", "line 9"],
    }

    # Explicit offset returns the [offset, offset + count) window in file order.
    page = client.get("/_internal/logs", params={"count": 2, "offset": 0}).json()
    assert page == {
        "total": 10,
        "offset": 0,
        "count": 2,
        "lines": ["line 0", "line 1"],
    }

    # Offset past EOF yields an empty window but still reports the total.
    past = client.get("/_internal/logs", params={"count": 5, "offset": 50}).json()
    assert past == {"total": 10, "offset": 50, "count": 0, "lines": []}


def test_logs_reads_rotated_files_in_order(monkeypatch, tmp_path):
    # logtee.py keeps `<name>` (active) plus `<name>.1` (newest backup) ..
    # `<name>.N` (oldest). The endpoint must stitch them oldest-first.
    log_file = tmp_path / "outpost.log"
    (tmp_path / "outpost.log.2").write_text("old 0\nold 1\n")
    (tmp_path / "outpost.log.1").write_text("mid 0\nmid 1\n")
    log_file.write_text("new 0\nnew 1\n")
    monkeypatch.setenv("OUTPOST_LOG_FILE", str(log_file))

    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    body = client.get("/_internal/logs", params={"count": 100, "offset": 0}).json()

    assert body["total"] == 6
    assert body["lines"] == [
        "old 0",
        "old 1",
        "mid 0",
        "mid 1",
        "new 0",
        "new 1",
    ]


def test_logtee_tees_and_rotates(tmp_path):
    log_file = tmp_path / "outpost.log"
    script = Path(__file__).resolve().parents[1] / "logtee.py"
    env = {
        **os.environ,
        # Tiny cap to force several rotations and prove disk stays bounded.
        "OUTPOST_LOG_MAX_BYTES": "40",
        "OUTPOST_LOG_BACKUP_COUNT": "2",
    }
    payload = "".join(f"line {i}\n" for i in range(30))

    result = subprocess.run(
        [sys.executable, str(script), str(log_file)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )

    # Console (stdout) still sees every line.
    assert "line 0" in result.stdout
    assert "line 29" in result.stdout

    # Rotation happened and the number of files is bounded to backupCount + 1.
    log_files = sorted(p.name for p in tmp_path.glob("outpost.log*"))
    assert log_files == ["outpost.log", "outpost.log.1", "outpost.log.2"]

    # The active file holds the most recent line.
    assert "line 29" in log_file.read_text()


def raise_on_send(exc: Exception):
    """Stub for AsyncClient.send, which every proxied request goes through."""

    async def _send(*args, **kwargs):
        raise exc

    return _send


def test_timeout_defaults(monkeypatch):
    proxy = load_proxy(monkeypatch)

    # Not httpx's 5s default, which is shorter than a degraded CoreDNS lookup.
    assert proxy.TIMEOUT.connect == 15.0
    assert proxy.TIMEOUT.read == 60.0
    assert proxy.TIMEOUT.write == 60.0
    assert proxy.TIMEOUT.pool == 60.0


def test_timeouts_are_env_configurable(monkeypatch):
    proxy = load_proxy(
        monkeypatch,
        env={"PROXY_CONNECT_TIMEOUT": "3", "PROXY_READ_TIMEOUT": "7.5"},
    )

    assert proxy.TIMEOUT.connect == 3.0
    assert proxy.TIMEOUT.read == 7.5
    assert proxy.TIMEOUT.write == 7.5
    assert proxy.TIMEOUT.pool == 7.5


def test_invalid_timeout_falls_back_to_default(monkeypatch):
    # A typo must not crashloop an otherwise-working outpost.
    proxy = load_proxy(
        monkeypatch,
        env={"PROXY_CONNECT_TIMEOUT": "abc", "PROXY_READ_TIMEOUT": "-1"},
    )

    assert proxy.TIMEOUT.connect == 15.0
    assert proxy.TIMEOUT.read == 60.0


def test_non_finite_timeout_falls_back_to_default(monkeypatch):
    # float() happily parses these, and a bare `<= 0` check lets them through
    # to httpx as a timeout that never fires.
    for raw in ("nan", "inf", "-inf", "Infinity"):
        proxy = load_proxy(monkeypatch, env={"PROXY_CONNECT_TIMEOUT": raw})

        assert proxy.TIMEOUT.connect == 15.0, raw


def test_sanitize_target_strips_credentials(monkeypatch):
    proxy = load_proxy(monkeypatch)

    # Userinfo and query strings are the two places a secret can hide.
    assert (
        proxy._sanitize_target("https://user:pa55@snipeit.internal/api?token=abc")
        == "https://snipeit.internal/api"
    )
    # A plain target is passed through unchanged, port included.
    assert (
        proxy._sanitize_target("https://kubernetes.default.svc")
        == "https://kubernetes.default.svc"
    )
    assert proxy._sanitize_target("http://10.0.0.1:6443") == "http://10.0.0.1:6443"
    # urlsplit drops the brackets off an IPv6 literal; rebuilding without them
    # would emit the ambiguous https://::1:8443.
    assert proxy._sanitize_target("https://[::1]:8443/api") == "https://[::1]:8443/api"
    assert proxy._sanitize_target("https://[fd00::1]/api") == "https://[fd00::1]/api"
    # Anything we cannot take apart is never echoed verbatim.
    assert proxy._sanitize_target("not a url") == "<redacted PROXY_TARGET>"


def test_upstream_failure_does_not_leak_target_credentials(monkeypatch, caplog):
    proxy = load_proxy(
        monkeypatch,
        env={"PROXY_TARGET": "https://svc:hunter2@internal.local/base?apikey=s3cret"},
    )

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(
            proxy.app.state.client,
            "send",
            raise_on_send(httpx.ConnectTimeout("timed out")),
        )
        with caplog.at_level(logging.WARNING, logger="proxy"):
            response = client.get("/api/v1/namespaces/kube-system")

    body = response.json()
    assert body["target"] == "https://internal.local/base"

    # The body and the log line are both readable from the settings page.
    serialized = response.text + "".join(r.getMessage() for r in caplog.records)
    assert "hunter2" not in serialized
    assert "s3cret" not in serialized


@pytest.mark.parametrize(
    "accept_encoding", ["gzip, deflate", "identity"], ids=["passthrough", "decoded"]
)
def test_connect_timeout_returns_504(monkeypatch, accept_encoding):
    proxy = load_proxy(monkeypatch)

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(
            proxy.app.state.client,
            "send",
            raise_on_send(httpx.ConnectTimeout("timed out")),
        )
        response = client.get(
            "/api/v1/namespaces/kube-system",
            headers={"Accept-Encoding": accept_encoding},
        )

    assert response.status_code == 504
    assert response.headers["content-type"].startswith("application/json")

    body = response.json()
    assert body["target"] == "https://kubernetes.default.svc"
    # start.sh passes `--hostname proxy` when TENANT_ID is unset.
    assert body["outpost"] == "proxy"
    assert "ConnectTimeout" in body["detail"]
    # The backend classifies an outpost 5xx as "Cluster API Server Unreachable"
    # precisely because the body is not a Kubernetes `Status` object.
    assert "kind" not in body


def test_connect_error_and_read_timeout_return_504(monkeypatch):
    for exc in (httpx.ConnectError("name not resolved"), httpx.ReadTimeout("slow")):
        proxy = load_proxy(monkeypatch)

        with TestClient(proxy.app) as client:
            monkeypatch.setattr(proxy.app.state.client, "send", raise_on_send(exc))
            response = client.get("/api/v1/namespaces/kube-system")

        assert response.status_code == 504, exc
        assert "kind" not in response.json()


def test_other_transport_error_returns_502(monkeypatch):
    proxy = load_proxy(monkeypatch)

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(
            proxy.app.state.client,
            "send",
            raise_on_send(httpx.RemoteProtocolError("bad chunk")),
        )
        response = client.get("/api/v1/namespaces/kube-system")

    assert response.status_code == 502

    body = response.json()
    assert "RemoteProtocolError" in body["detail"]
    assert "kind" not in body


def test_transport_failure_logs_one_warning_without_traceback(monkeypatch, caplog):
    proxy = load_proxy(monkeypatch)

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(
            proxy.app.state.client,
            "send",
            raise_on_send(httpx.ConnectTimeout("timed out")),
        )
        with caplog.at_level(logging.WARNING, logger="proxy"):
            client.get("/api/v1/namespaces/kube-system")

    records = [record for record in caplog.records if record.name == "proxy"]
    assert len(records) == 1
    assert records[0].exc_info is None
    assert "ConnectTimeout" in records[0].getMessage()


def test_invalid_target_url_returns_502_not_an_opaque_500(monkeypatch):
    # httpx.InvalidURL is a bare Exception, not a TransportError, so a bad port
    # in PROXY_TARGET used to escape the handler as a 500 plus a traceback.
    proxy = load_proxy(
        monkeypatch, env={"PROXY_TARGET": "https://kubernetes.default.svc:notaport"}
    )

    with TestClient(proxy.app) as client:
        response = client.get("/api/v1/namespaces/kube-system")

    assert response.status_code == 502

    body = response.json()
    assert "InvalidURL" in body["detail"]
    # Names the configuration, not the network: a different fix for the reader.
    assert "valid URL" in body["error"]
    assert "kind" not in body


def test_outpost_identity_uses_tailnet_hostname(monkeypatch):
    proxy = load_proxy(monkeypatch, env={"TENANT_ID": "acme", "NAME": "eks-prod"})

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(
            proxy.app.state.client,
            "send",
            raise_on_send(httpx.ConnectTimeout("timed out")),
        )
        response = client.get("/api/v1/namespaces/kube-system")

    assert response.json()["outpost"] == "acme-eks-prod-outpost"


def test_single_client_is_reused_across_requests(monkeypatch):
    proxy = load_proxy(monkeypatch)

    constructed = []

    class CountingClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            constructed.append(self)

    monkeypatch.setattr(proxy.httpx, "AsyncClient", CountingClient)

    calls = []

    async def fake_send(request, **kwargs):
        calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=httpx.ByteStream(b'{"ok": true}'),
        )

    with TestClient(proxy.app) as client:
        monkeypatch.setattr(proxy.app.state.client, "send", fake_send)

        assert client.get("/api/v1/namespaces/kube-system").status_code == 200
        assert client.get("/api/v1/nodes").json() == {"ok": True}

    # One client for the process, not one per proxied request.
    assert len(constructed) == 1
    assert calls == [
        "https://kubernetes.default.svc/api/v1/namespaces/kube-system",
        "https://kubernetes.default.svc/api/v1/nodes",
    ]


def test_logtee_rejects_non_positive_config(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import logtee

    # Non-positive / unparseable values must fall back to the safe defaults so
    # rotation (and the bounded-log guarantee) can't be silently disabled.
    monkeypatch.setenv("OUTPOST_LOG_MAX_BYTES", "0")
    assert logtee._positive_int_env("OUTPOST_LOG_MAX_BYTES", 5000000) == 5000000

    monkeypatch.setenv("OUTPOST_LOG_BACKUP_COUNT", "-1")
    assert logtee._positive_int_env("OUTPOST_LOG_BACKUP_COUNT", 3) == 3

    monkeypatch.setenv("OUTPOST_LOG_MAX_BYTES", "notanint")
    assert logtee._positive_int_env("OUTPOST_LOG_MAX_BYTES", 5000000) == 5000000

    monkeypatch.setenv("OUTPOST_LOG_MAX_BYTES", "1024")
    assert logtee._positive_int_env("OUTPOST_LOG_MAX_BYTES", 5000000) == 1024


def test_logs_missing_file_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPOST_LOG_FILE", str(tmp_path / "missing.log"))

    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    body = client.get("/_internal/logs").json()

    assert body == {"total": 0, "offset": 0, "count": 0, "lines": []}


def test_logs_rejects_invalid_params(monkeypatch, tmp_path):
    log_file = tmp_path / "outpost.log"
    log_file.write_text("line\n")
    monkeypatch.setenv("OUTPOST_LOG_FILE", str(log_file))

    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    assert client.get("/_internal/logs", params={"count": 0}).status_code == 400
    assert client.get("/_internal/logs", params={"offset": -1}).status_code == 400


def test_internal_routes_not_proxied(monkeypatch):
    proxy = load_proxy(monkeypatch)
    client = TestClient(proxy.app)

    # /_internal/version must be served locally; if it fell through to the
    # catch-all proxy it would try to reach PROXY_TARGET and not return our body.
    response = client.get("/_internal/version")

    assert response.status_code == 200
    assert "version" in response.json()


@pytest.mark.parametrize(
    ("accept_encoding", "expected"),
    [
        ("gzip", True),
        ("GZip", True),
        ("deflate, gzip;q=0.5", True),
        ("gzip;q=0", False),
        ("gzip; q=0.000", False),
        ("gzip;q=abc", False),
        ("br, zstd", False),
        ("identity", False),
    ],
)
def test_accepts_gzip(monkeypatch, accept_encoding, expected):
    proxy = load_proxy(monkeypatch)

    assert proxy.accepts_gzip({"Accept-Encoding": accept_encoding}) is expected


# Git smart-HTTP streaming. These run the proxy under a real uvicorn server
# against a real upstream, because the TestClient transport buffers the whole
# response and so cannot show whether the proxy streams.


@contextmanager
def serve_upstream(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def serve_proxy(proxy) -> Iterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    # No log config, so uvicorn's records propagate to caplog.
    server = uvicorn.Server(
        uvicorn.Config(proxy.app, log_level="warning", log_config=None)
    )
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "proxy did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def read_request_body(handler: BaseHTTPRequestHandler) -> bytes:
    if "chunked" in handler.headers.get("Transfer-Encoding", ""):
        body = b""
        while size := int(handler.rfile.readline().split(b";")[0], 16):
            body += handler.rfile.read(size)
            handler.rfile.readline()
        handler.rfile.readline()
        return body
    return handler.rfile.read(int(handler.headers.get("Content-Length", 0)))


def write_chunk(handler: BaseHTTPRequestHandler, data: bytes) -> None:
    handler.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
    handler.wfile.flush()


def git_http_backend_handler(project_root: Path) -> type[BaseHTTPRequestHandler]:
    """Serve repositories under project_root with git's own smart-HTTP CGI."""

    class GitHttpBackend(BaseHTTPRequestHandler):
        def do_GET(self):
            self.run_backend()

        def do_POST(self):
            self.run_backend()

        def run_backend(self):
            path, _, query = self.path.partition("?")
            env = {
                "PATH": os.environ["PATH"],
                "GIT_PROJECT_ROOT": str(project_root),
                "GIT_HTTP_EXPORT_ALL": "1",
                "REQUEST_METHOD": self.command,
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "REMOTE_ADDR": "127.0.0.1",
            }
            for name, value in self.headers.items():
                env["HTTP_" + name.upper().replace("-", "_")] = value
            output = subprocess.run(
                ["git", "http-backend"],
                input=read_request_body(self),
                env=env,
                capture_output=True,
                check=True,
            ).stdout
            head, _, body = output.partition(b"\r\n\r\n")
            status = 200
            headers = []
            for line in head.decode().split("\r\n"):
                name, _, value = line.partition(": ")
                if name.lower() == "status":
                    status = int(value.split()[0])
                else:
                    headers.append((name, value))
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return GitHttpBackend


def run_git(*args: str, cwd: Path, home: Path) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        "GIT_TERMINAL_PROMPT": "0",
        "NO_PROXY": "*",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_clone_and_push_through_the_proxy(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Outpost Test\n\temail = outpost@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
    )
    project_root = tmp_path / "srv"
    bare = project_root / "team" / "app.git"
    bare.mkdir(parents=True)
    run_git("init", "--bare", cwd=bare, home=home)
    run_git("config", "http.receivepack", "true", cwd=bare, home=home)

    seed = tmp_path / "seed"
    seed.mkdir()
    run_git("init", cwd=seed, home=home)
    # Incompressible content, so the pack spans many chunks on the way through.
    (seed / "blob.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    run_git("add", ".", cwd=seed, home=home)
    run_git("commit", "-m", "seed", cwd=seed, home=home)
    run_git("push", str(bare), "main", cwd=seed, home=home)

    with serve_upstream(git_http_backend_handler(project_root)) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost:
            run_git(
                "clone", f"{outpost}/team/app.git", "clone", cwd=tmp_path, home=home
            )
            clone = tmp_path / "clone"
            assert (clone / "blob.bin").read_bytes() == (seed / "blob.bin").read_bytes()

            (clone / "change.txt").write_text("pushed through the outpost\n")
            run_git("add", ".", cwd=clone, home=home)
            run_git("commit", "-m", "through the outpost", cwd=clone, home=home)
            run_git("push", "origin", "main", cwd=clone, home=home)

    assert (
        run_git("log", "-1", "--format=%s", "main", cwd=bare, home=home).strip()
        == "through the outpost"
    )


def test_git_response_streams_before_the_target_finishes(monkeypatch):
    released = threading.Event()
    upstream_finished = threading.Event()

    class SlowPack(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            read_request_body(self)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-result")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            write_chunk(self, b"first")
            released.wait(5)
            # Each gap is under PROXY_READ_TIMEOUT, the whole body is not: the
            # timeout bounds the wait for the next chunk, not the transfer.
            for _ in range(5):
                time.sleep(0.3)
                write_chunk(self, b"more")
            write_chunk(self, b"")
            upstream_finished.set()

        def log_message(self, *args):
            pass

    with serve_upstream(SlowPack) as upstream:
        proxy = load_proxy(
            monkeypatch, env={"PROXY_TARGET": upstream, "PROXY_READ_TIMEOUT": "1"}
        )
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            with client.stream(
                "POST", f"{outpost}/team/app.git/git-upload-pack", content=b"0000"
            ) as response:
                chunks = response.iter_raw()
                first = next(chunks)
                target_was_still_sending = not upstream_finished.is_set()
                released.set()
                rest = b"".join(chunks)

    assert first == b"first"
    assert target_was_still_sending
    assert rest == b"more" * 5


GZIPPED_BODY = b'{"id": 2, "name": "platform"}'


def gzip_upstream(
    received: list[tuple[str, Message, bytes]],
) -> type[BaseHTTPRequestHandler]:
    class GzipEverything(BaseHTTPRequestHandler):
        def do_GET(self):
            self.answer()

        def do_POST(self):
            self.answer()

        def answer(self):
            received.append((self.path, self.headers, read_request_body(self)))
            compressed = gzip.compress(GZIPPED_BODY)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(compressed)))
            self.end_headers()
            self.wfile.write(compressed)

        def log_message(self, *args):
            pass

    return GzipEverything


@pytest.mark.parametrize(
    ("path", "accept_encoding"),
    [
        ("/team/app.git/info/refs?service=git-upload-pack", "gzip"),
        ("/apis/apps/v1/replicasets?limit=500", "gzip, deflate, br, zstd"),
    ],
    ids=["git", "api"],
)
def test_response_keeps_its_encoding_for_clients_that_accept_gzip(
    monkeypatch, path, accept_encoding
):
    received: list[tuple[str, Message, bytes]] = []

    with serve_upstream(gzip_upstream(received)) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            with client.stream(
                "GET", f"{outpost}{path}", headers={"Accept-Encoding": accept_encoding}
            ) as response:
                raw = b"".join(response.iter_raw())

    assert received[0][1]["Accept-Encoding"] == accept_encoding
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["content-length"] == str(len(raw))
    assert gzip.decompress(raw) == GZIPPED_BODY


@pytest.mark.parametrize(
    ("method", "client_headers", "content"),
    [
        ("GET", {}, None),
        ("GET", {"Accept-Encoding": "br, zstd"}, None),
        ("POST", {"Accept-Encoding": "gzip"}, iter([b"{}"])),
    ],
    ids=["no-accept-encoding", "no-gzip", "not-a-get"],
)
def test_api_response_is_decoded_for_clients_that_do_not_accept_gzip(
    monkeypatch, method, client_headers, content
):
    received: list[tuple[str, Message, bytes]] = []

    with serve_upstream(gzip_upstream(received)) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            del client.headers["Accept-Encoding"]
            response = client.request(
                method,
                f"{outpost}/apis/apps/v1/replicasets?limit=500",
                headers=client_headers,
                content=content,
            )

    # Only encodings the outpost decodes, whatever the client listed.
    assert received[0][1]["Accept-Encoding"] == "gzip, deflate"
    assert "content-encoding" not in response.headers
    assert response.headers["content-length"] == str(len(GZIPPED_BODY))
    assert response.content == GZIPPED_BODY


def test_passthrough_drops_a_content_length_sent_beside_chunked_framing(monkeypatch):
    class ChunkedWithStaleLength(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Content-Length", "9999")
            self.end_headers()
            write_chunk(self, GZIPPED_BODY)
            write_chunk(self, b"")

        def log_message(self, *args):
            pass

    with serve_upstream(ChunkedWithStaleLength) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            response = client.get(
                f"{outpost}/apis/apps/v1/replicasets",
                headers={"Accept-Encoding": "gzip"},
            )

    assert "content-length" not in response.headers
    assert response.content == GZIPPED_BODY


def test_git_request_reaches_the_target_as_the_client_sent_it(monkeypatch):
    received: list[tuple[str, Message, bytes]] = []
    request_body = gzip.compress(b"0032want " + b"a" * 40 + b"\n00000009done\n")

    with serve_upstream(gzip_upstream(received)) as upstream:
        proxy = load_proxy(
            monkeypatch, env={"PROXY_TARGET": upstream}, token="outpost-token"
        )
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            post_response = client.post(
                f"{outpost}/team/app.git/git-upload-pack",
                content=request_body,
                headers={
                    "Content-Encoding": "gzip",
                    "Accept-Encoding": "deflate, gzip, br, zstd",
                    "Authorization": CALLER_BASIC_AUTH,
                },
            )
            get_response = client.get(
                f"{outpost}/team/app.git/info/refs?service=git-receive-pack",
                headers={"Accept-Encoding": "gzip"},
            )

    assert post_response.status_code == 200
    assert get_response.status_code == 200
    (post_path, post_headers, post_body), (get_path, get_headers, _) = received
    assert post_path == "/team/app.git/git-upload-pack"
    assert post_body == request_body
    assert post_headers["Content-Encoding"] == "gzip"
    assert post_headers["Accept-Encoding"] == "deflate, gzip, br, zstd"
    assert post_headers.get_all("Authorization") == [CALLER_BASIC_AUTH]
    assert get_path == "/team/app.git/info/refs?service=git-receive-pack"
    assert get_headers["Authorization"] == "Bearer outpost-token"
    # A bodyless GET goes out without a body framing header.
    assert "Transfer-Encoding" not in get_headers


def test_git_drops_headers_named_in_connection(monkeypatch):
    received: list[Message] = []

    class NamesAHopHeader(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.headers)
            read_request_body(self)
            self.send_response(200)
            self.send_header("Connection", "X-Target-Hop")
            self.send_header("X-Target-Hop", "target-only")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with serve_upstream(NamesAHopHeader) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            response = client.post(
                f"{outpost}/team/app.git/git-upload-pack",
                content=b"0000",
                headers={"Connection": "keep-alive, X-Client-Hop", "X-Client-Hop": "1"},
            )

    assert response.status_code == 200
    assert "X-Client-Hop" not in received[0]
    assert "x-target-hop" not in response.headers


def test_client_hanging_up_mid_upload_is_not_an_outpost_error(monkeypatch, caplog):
    target_saw_eof = threading.Event()

    class AwaitsUpload(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                read_request_body(self)
            except ValueError:
                pass
            target_saw_eof.set()

        def log_message(self, *args):
            pass

    with serve_upstream(AwaitsUpload) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, caplog.at_level(logging.INFO):
            host, port = outpost.removeprefix("http://").split(":")
            with socket.create_connection((host, int(port))) as client:
                client.sendall(
                    b"POST /team/app.git/git-receive-pack HTTP/1.1\r\n"
                    b"Host: outpost\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"4\r\n0000\r\n"
                )
                time.sleep(0.3)
            assert target_saw_eof.wait(5)
            time.sleep(0.3)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("disconnected while uploading" in r.getMessage() for r in caplog.records)


def test_git_target_unreachable_returns_the_json_envelope(monkeypatch):
    proxy = load_proxy(
        monkeypatch, env={"PROXY_TARGET": f"http://127.0.0.1:{unused_port()}"}
    )

    with TestClient(proxy.app) as client:
        response = client.get("/team/app.git/info/refs?service=git-upload-pack")

    assert response.status_code == 504
    body = response.json()
    assert set(body) == {"error", "outpost", "target", "detail", "version"}
    assert "ConnectError" in body["detail"]


def test_git_target_failing_mid_stream_aborts_the_client_connection(monkeypatch):
    class DiesMidPack(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            read_request_body(self)
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            write_chunk(self, b"partial pack")
            self.close_connection = True

        def log_message(self, *args):
            pass

    with serve_upstream(DiesMidPack) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost, httpx.Client(trust_env=False) as client:
            with client.stream(
                "POST", f"{outpost}/team/app.git/git-upload-pack", content=b"0000"
            ) as response:
                assert response.status_code == 200
                # Never a clean end of body that would pass a truncated pack off
                # as a whole one.
                with pytest.raises(httpx.RemoteProtocolError):
                    response.read()


def test_client_disconnect_mid_stream_closes_the_target_connection(monkeypatch):
    target_saw_close = threading.Event()

    class EndlessPack(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            read_request_body(self)
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for _ in range(200):
                    write_chunk(self, b"x" * 1024)
                    time.sleep(0.05)
            except OSError:
                target_saw_close.set()

        def log_message(self, *args):
            pass

    with serve_upstream(EndlessPack) as upstream:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": upstream})
        with serve_proxy(proxy) as outpost:
            with (
                httpx.Client(trust_env=False) as client,
                client.stream(
                    "POST", f"{outpost}/team/app.git/git-upload-pack", content=b"0000"
                ) as response,
            ):
                next(response.iter_raw())

            assert target_saw_close.wait(5)


class _Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, *args):
        pass


@contextmanager
def serve_tls_upstream(ca: trustme.CA) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hello)
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    ca.issue_cert("localhost").configure_cert(context)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_target_certificate_is_verified_by_default(monkeypatch):
    # Arrange
    with serve_tls_upstream(trustme.CA()) as target:
        proxy = load_proxy(monkeypatch, env={"PROXY_TARGET": target})

        # Act
        with TestClient(proxy.app) as client:
            response = client.get("/hello")

    # Assert
    assert response.status_code == 502
    assert response.json()["error"] == (
        "Outpost could not verify its proxy target's TLS certificate. "
        "If its issuer is untrusted, set CA_BUNDLE to that CA. If it is "
        "expired or doesn't name the target's host, fix the certificate"
    )


def test_ca_bundle_trusts_a_private_ca(monkeypatch, tmp_path):
    # Arrange
    ca = trustme.CA()
    ca_bundle = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_bundle))
    with serve_tls_upstream(ca) as target:
        proxy = load_proxy(
            monkeypatch, env={"PROXY_TARGET": target, "CA_BUNDLE": str(ca_bundle)}
        )

        # Act
        with TestClient(proxy.app) as client:
            response = client.get("/hello")

    # Assert
    assert response.status_code == 200
    assert response.text == "hello"


def test_verify_tls_false_skips_the_check(monkeypatch):
    # Arrange
    with serve_tls_upstream(trustme.CA()) as target:
        proxy = load_proxy(
            monkeypatch, env={"PROXY_TARGET": target, "VERIFY_TLS": "false"}
        )

        # Act
        with TestClient(proxy.app) as client:
            response = client.get("/hello")

    # Assert
    assert response.status_code == 200


@pytest.mark.parametrize("value", ["yes", "0", ""])
def test_verify_tls_rejects_other_values(monkeypatch, value):
    with pytest.raises(RuntimeError, match="VERIFY_TLS must be true or false"):
        load_proxy(monkeypatch, env={"VERIFY_TLS": value})


@pytest.mark.parametrize("signer", ["public", "service_account"])
def test_service_account_ca_adds_to_the_public_cas(monkeypatch, tmp_path, signer):
    # Arrange
    cas = {"public": trustme.CA(), "service_account": trustme.CA()}
    public_cas = tmp_path / "public.pem"
    cas["public"].cert_pem.write_to_path(str(public_cas))
    k8s_ca = tmp_path / "k8s.pem"
    cas["service_account"].cert_pem.write_to_path(str(k8s_ca))
    proxy = load_proxy(monkeypatch)
    verify = proxy.tls_verification(True, None, k8s_ca, str(public_cas))

    # Act
    with serve_tls_upstream(cas[signer]) as target:
        with httpx.Client(verify=verify, trust_env=False) as client:
            response = client.get(f"{target}/hello")

    # Assert
    assert response.status_code == 200
