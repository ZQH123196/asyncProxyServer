"""音色管理 HTTP 透传单测：原样转发、路径段编码、大上传体与 502/504 边界。

全部离线 mock 上游 `requests.Session`，经真实 ASGI 路由调用进入应用，
不请求真实 sglang-omni，也不把上传音频落盘或写日志。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import requests

from voices_proxy import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
    DEFAULT_UPLOAD_READ_TIMEOUT_SECONDS,
    InvalidVoiceName,
    VoicesProxy,
    build_voices_proxy,
    encode_voice_name,
    validate_voice_name,
)

BASE_URL = "http://127.0.0.1:1"
VOICES_URL = f"{BASE_URL}/v1/audio/voices"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        content: bytes = b"",
        content_type: str = "application/json",
    ):
        self.status_code = status_code
        self.content = content
        self.headers = {"Content-Type": content_type} if content_type is not None else {}


class FakeHttp:
    def __init__(self, response: FakeResponse | None = None, error: BaseException | None = None):
        self.response = response
        self.error = error
        self.calls: list[tuple[str, str, dict]] = []

    def _call(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response

    def get(self, url, **kwargs):
        return self._call("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._call("DELETE", url, **kwargs)


def _asgi_request(
    app,
    method: str,
    path: str,
    *,
    query_string: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
):
    """不依赖 httpx 的最小 ASGI 调用器，走完 FastAPI 路由匹配与 Request 解析。"""

    async def scenario():
        raw_headers = [
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in (headers or {}).items()
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": quote(path).encode("latin-1"),
            "query_string": query_string.encode("latin-1"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = None
        response_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_headers.extend(message.get("headers", []))
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await app(scope, receive, send)
        header_map = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_headers
        }
        return status_code, header_map, b"".join(chunks)

    return asyncio.run(scenario())


def _multipart_body(boundary: str, audio_bytes: bytes) -> bytes:
    b = boundary.encode("latin-1")
    return b"".join(
        [
            b"--" + b + b"\r\n",
            b'Content-Disposition: form-data; name="name"\r\n\r\n',
            b"v-0123456789abcdef0123456789abcdef\r\n",
            b"--" + b + b"\r\n",
            b'Content-Disposition: form-data; name="consent"\r\n\r\n',
            b"owner-authorized\r\n",
            b"--" + b + b"\r\n",
            b'Content-Disposition: form-data; name="ref_text"\r\n\r\n',
            "你好，这是校准台词。\r\n".encode("utf-8"),
            b"--" + b + b"\r\n",
            b'Content-Disposition: form-data; name="audio_sample"; filename="sample.wav"\r\n',
            b"Content-Type: audio/wav\r\n\r\n",
            audio_bytes,
            b"\r\n--" + b + b"--\r\n",
        ]
    )


def test_get_voices_forwards_query_and_returns_upstream_response(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    upstream_body = '{"uploaded_voice_names":["v-abc"]}'.encode()
    upstream_ct = "application/json; charset=utf-8"
    fake = FakeHttp(
        response=FakeResponse(200, content=upstream_body, content_type=upstream_ct)
    )
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, headers, body = _asgi_request(
        isolated_runtime.app,
        "GET",
        "/v1/audio/voices",
        query_string="names_only=true",
    )

    assert status == 200
    assert headers["content-type"] == upstream_ct
    assert body == upstream_body
    assert len(fake.calls) == 1
    method, url, kwargs = fake.calls[0]
    assert method == "GET"
    assert url == f"{VOICES_URL}?names_only=true"
    assert kwargs["timeout"] == (
        DEFAULT_CONNECT_TIMEOUT_SECONDS,
        DEFAULT_READ_TIMEOUT_SECONDS,
    )
    assert kwargs["allow_redirects"] is False


def test_get_voices_without_query_forwarded_without_question_mark(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, _, _ = _asgi_request(isolated_runtime.app, "GET", "/v1/audio/voices")

    assert status == 200
    assert fake.calls[0][1] == VOICES_URL


@pytest.mark.parametrize("status_code", [200, 400, 413, 422])
def test_post_voices_forwards_multipart_raw_body_and_preserves_status(
    isolated_runtime, monkeypatch, status_code
):
    runtime = isolated_runtime.runtime
    boundary = "----asyncProxyVoiceBoundary123456"
    audio_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00\xff\x01\xfe" * 32
    raw_body = _multipart_body(boundary, audio_bytes)
    content_type = f"multipart/form-data; boundary={boundary}"
    upstream_body = json.dumps(
        {"detail": "upstream", "status": status_code}, ensure_ascii=False
    ).encode()
    fake = FakeHttp(response=FakeResponse(status_code, content=upstream_body))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, headers, body = _asgi_request(
        isolated_runtime.app,
        "POST",
        "/v1/audio/voices",
        headers={"Content-Type": content_type},
        body=raw_body,
    )

    assert status == status_code
    assert body == upstream_body
    assert headers["content-type"] == "application/json"
    method, url, kwargs = fake.calls[0]
    assert method == "POST"
    assert url == VOICES_URL
    assert kwargs["data"] == raw_body
    assert kwargs["headers"] == {"Content-Type": content_type}
    assert kwargs["timeout"] == (
        DEFAULT_CONNECT_TIMEOUT_SECONDS,
        DEFAULT_UPLOAD_READ_TIMEOUT_SECONDS,
    )
    assert kwargs["allow_redirects"] is False
    # 原始 multipart 边界、表单字段与音频字节逐字节保留
    assert boundary.encode("latin-1") in kwargs["data"]
    assert b'name="name"' in kwargs["data"]
    assert b'name="consent"' in kwargs["data"]
    assert b'name="ref_text"' in kwargs["data"]
    assert b'name="audio_sample"; filename="sample.wav"' in kwargs["data"]
    assert audio_bytes in kwargs["data"]


def test_post_voices_accepts_and_forwards_large_body_over_11_mib(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    boundary = "----asyncProxyLargeBodyBoundary"
    content_type = f"multipart/form-data; boundary={boundary}"
    # 11 MiB + 额外字节，覆盖 ≥11 MiB 上传体不被截断或拒绝
    audio_bytes = b"\x00\xff\x10\x7f" * ((11 * 1024 * 1024) // 4 + 4096)
    raw_body = _multipart_body(boundary, audio_bytes)
    assert len(raw_body) > 11 * 1024 * 1024
    upstream_body = b'{"ok":true}'
    fake = FakeHttp(response=FakeResponse(200, content=upstream_body))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, _, body = _asgi_request(
        isolated_runtime.app,
        "POST",
        "/v1/audio/voices",
        headers={"Content-Type": content_type},
        body=raw_body,
    )

    assert status == 200
    assert body == upstream_body
    forwarded = fake.calls[0][2]["data"]
    assert len(forwarded) == len(raw_body)
    assert forwarded == raw_body
    assert fake.calls[0][2]["headers"] == {"Content-Type": content_type}


@pytest.mark.parametrize("status_code", [200, 404])
def test_delete_voice_forwards_status_and_body(isolated_runtime, monkeypatch, status_code):
    runtime = isolated_runtime.runtime
    upstream_body = json.dumps({"deleted": status_code == 200}).encode()
    fake = FakeHttp(response=FakeResponse(status_code, content=upstream_body))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, headers, body = _asgi_request(
        isolated_runtime.app, "DELETE", "/v1/audio/voices/v-abc123"
    )

    assert status == status_code
    assert body == upstream_body
    assert headers["content-type"] == "application/json"
    method, url, kwargs = fake.calls[0]
    assert method == "DELETE"
    assert url == f"{VOICES_URL}/v-abc123"
    assert kwargs["timeout"] == (
        DEFAULT_CONNECT_TIMEOUT_SECONDS,
        DEFAULT_READ_TIMEOUT_SECONDS,
    )
    assert kwargs["allow_redirects"] is False


@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
def test_voices_route_passes_3xx_through_without_following_redirects(
    isolated_runtime, monkeypatch, status_code
):
    runtime = isolated_runtime.runtime
    upstream_body = json.dumps({"status": status_code}).encode()
    fake = FakeHttp(response=FakeResponse(status_code, content=upstream_body))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, headers, body = _asgi_request(
        isolated_runtime.app, "GET", "/v1/audio/voices"
    )

    assert status == status_code
    assert body == upstream_body
    assert headers["content-type"] == "application/json"
    assert fake.calls[0][2]["allow_redirects"] is False


@pytest.mark.parametrize(
    ("name", "expected_path"),
    [
        ("a/b", "/v1/audio/voices/a%2Fb"),
        ("中文 名", "/v1/audio/voices/%E4%B8%AD%E6%96%87%20%E5%90%8D"),
        ("v-abc.def", "/v1/audio/voices/v-abc.def"),
        ("Narrator_01", "/v1/audio/voices/Narrator_01"),
    ],
)
def test_delete_voice_outbound_request_target_stays_under_voices_prefix(name, expected_path):
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    proxy = VoicesProxy(base_url="http://upstream.local:8000/", http=fake)

    proxy.delete_voice(name)

    _, url, kwargs = fake.calls[0]
    prepared = requests.Request("DELETE", url).prepare()
    assert prepared.path_url == expected_path
    assert prepared.path_url.startswith("/v1/audio/voices/")
    assert prepared.url == f"http://upstream.local:8000{expected_path}"
    assert kwargs["allow_redirects"] is False
    assert encode_voice_name(name) == expected_path.rsplit("/", 1)[1]


@pytest.mark.parametrize(
    ("name", "expected_path"),
    [
        ("中文 名", "/v1/audio/voices/%E4%B8%AD%E6%96%87%20%E5%90%8D"),
        ("v-abc.def", "/v1/audio/voices/v-abc.def"),
        ("Narrator_01", "/v1/audio/voices/Narrator_01"),
    ],
)
def test_delete_voice_route_preserves_legal_names_and_outbound_target(
    isolated_runtime, monkeypatch, name, expected_path
):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, _, _ = _asgi_request(
        isolated_runtime.app, "DELETE", f"/v1/audio/voices/{name}"
    )

    assert status == 200
    assert len(fake.calls) == 1
    prepared = requests.Request("DELETE", fake.calls[0][1]).prepare()
    assert prepared.path_url == expected_path
    assert prepared.path_url.startswith("/v1/audio/voices/")


def test_delete_voice_route_encodes_slash_without_leaving_prefix(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    response = asyncio.run(isolated_runtime.app.state.delete_voice("a/b"))

    assert response.status_code == 200
    prepared = requests.Request("DELETE", fake.calls[0][1]).prepare()
    assert prepared.path_url == "/v1/audio/voices/a%2Fb"
    assert prepared.path_url.startswith("/v1/audio/voices/")


@pytest.mark.parametrize(
    "name",
    [".", "..", "../evil", "a/../b", "a/./b", "%2e%2e", "%252e%252e", "a\\..\\b", ""],
)
def test_dangerous_voice_name_rejected_before_upstream_call(name):
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    proxy = VoicesProxy(base_url="http://upstream.local:8000/", http=fake)

    with pytest.raises(InvalidVoiceName):
        proxy.delete_voice(name)

    assert fake.calls == []


@pytest.mark.parametrize("name", [".", ".."])
def test_delete_voice_route_rejects_dot_segments_with_structured_400(
    isolated_runtime, monkeypatch, name
):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    status, headers, body = _asgi_request(
        isolated_runtime.app, "DELETE", f"/v1/audio/voices/{name}"
    )

    assert status == 400
    assert headers["content-type"].startswith("application/json")
    payload = json.loads(body)
    assert payload["error"]["code"] == "invalid_voice_name"
    assert payload["error"]["type"] == "invalid_voice_name"
    assert payload["error"]["message"]
    assert fake.calls == []


@pytest.mark.parametrize(
    "name",
    ["../evil", "a/../b", "a/./b", "%2e%2e", "%252e%252e", "a\\..\\b"],
)
def test_delete_voice_route_rejects_encoded_dangerous_names_with_structured_400(
    isolated_runtime, monkeypatch, name
):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    response = asyncio.run(isolated_runtime.app.state.delete_voice(name))

    assert response.status_code == 400
    payload = json.loads(response.body)
    assert payload["error"]["code"] == "invalid_voice_name"
    assert fake.calls == []


def test_validate_voice_name_allows_normal_names_and_rejects_dot_segments():
    for name in ("v-abc.def", "Narrator_01", "a/b", "中文 名"):
        validate_voice_name(name)
    for name in (".", "..", "../evil", "a/../b", "%2e%2e", ""):
        with pytest.raises(InvalidVoiceName):
            validate_voice_name(name)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/audio/voices", b""),
        ("POST", "/v1/audio/voices", b"multipart-body"),
        ("DELETE", "/v1/audio/voices/v-abc123", b""),
    ],
)
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_code"),
    [
        (requests.Timeout("read timed out"), 504, "upstream_timeout"),
        (requests.ConnectionError("connection refused"), 502, "upstream_unavailable"),
    ],
)
def test_voices_upstream_transport_errors_return_structured_json(
    isolated_runtime,
    monkeypatch,
    method,
    path,
    body,
    error,
    expected_status,
    expected_code,
):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(error=error)
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)
    headers = {"Content-Type": "multipart/form-data; boundary=x"} if method == "POST" else {}

    status, response_headers, response_body = _asgi_request(
        isolated_runtime.app,
        method,
        path,
        headers=headers,
        body=body,
    )

    assert status == expected_status
    assert response_headers["content-type"].startswith("application/json")
    payload = json.loads(response_body)
    assert set(payload) == {"error"}
    assert payload["error"]["code"] == expected_code
    assert payload["error"]["type"] == expected_code
    assert payload["error"]["message"]
    # 不把 requests 内部异常原文泄漏到响应体
    assert str(error) not in response_body.decode("utf-8")
    assert "Traceback" not in response_body.decode("utf-8")


def test_build_voices_proxy_derives_origin_and_normalizes_explicit_base_url():
    derived_env = SimpleNamespace(
        sglang_url="https://sglang.example.com:8443/api/v1/audio/speech",
        sglang_base_url="",
    )
    proxy = build_voices_proxy(derived_env)
    try:
        assert proxy.base_url == "https://sglang.example.com:8443"
        assert isinstance(proxy.http, requests.Session)
    finally:
        proxy.close()

    explicit_env = SimpleNamespace(
        sglang_url="http://localhost:8000/v1/audio/speech",
        sglang_base_url="http://127.0.0.1:9000/",
    )
    explicit = build_voices_proxy(explicit_env)
    try:
        assert explicit.base_url == "http://127.0.0.1:9000"
    finally:
        explicit.close()


def test_voices_routes_reuse_shared_session_across_requests(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    fake = FakeHttp(response=FakeResponse(200, content=b"{}"))
    monkeypatch.setattr(runtime.voices_proxy, "http", fake)

    _asgi_request(isolated_runtime.app, "GET", "/v1/audio/voices")
    _asgi_request(isolated_runtime.app, "DELETE", "/v1/audio/voices/v-abc")

    assert len(fake.calls) == 2
    assert runtime.voices_proxy.http is fake


def test_runtime_close_closes_voices_proxy_session(isolated_runtime):
    runtime = isolated_runtime.runtime
    closed = []

    class ClosingHttp(FakeHttp):
        def close(self):
            closed.append(True)

    runtime.voices_proxy.http = ClosingHttp(response=FakeResponse(200, content=b"{}"))
    runtime.close()
    runtime.close()

    assert closed == [True]
