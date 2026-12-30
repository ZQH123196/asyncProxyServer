"""上游透传单测：原始请求体原样转发，错误映射保持不变。"""

import http.client
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.models import Response

from tts_backends import (
    NON_RETRYABLE_HTTP_ERROR_CODE,
    NON_RETRYABLE_HTTP_STATUSES,
    SglangBackend,
    TtsBackendError,
    build_backend,
    build_pooled_session,
)

WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24


class FakeResponse:
    def __init__(self, status_code: int = 200, *, content: bytes = b"", text: str | None = None):
        self.status_code = status_code
        self.content = content
        self.text = text if text is not None else content.decode("utf-8", errors="replace")


class FakeHttp:
    def __init__(self, response=None):
        self.response = response
        self.calls: list[tuple[str, str, dict]] = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def test_sglang_backend_forwards_raw_body_unchanged_and_maps_http_error():
    http = FakeHttp(response=FakeResponse(200, content=WAV_BYTES))
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=3600,
        max_attempts=3,
        http=http,
    )

    raw_body = '{"model":"任意模型名","input":"你好"}'.encode()
    audio = backend.generate(raw_body)

    assert audio == WAV_BYTES
    _, url, kwargs = http.calls[0]
    assert url == "http://sglang:8000/v1/audio/speech"
    assert kwargs["data"] == raw_body
    assert kwargs["headers"] == {"Content-Type": "application/json"}
    assert kwargs["timeout"] == 3600

    failing = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=3600,
        max_attempts=3,
        http=FakeHttp(response=FakeResponse(502, text="bad gateway")),
    )
    with pytest.raises(TtsBackendError) as ctx:
        failing.generate(b"{}")
    assert ctx.value.error_code == "tts_upstream_http_error"
    assert ctx.value.retryable is True
    assert "502" in str(ctx.value)
    assert "bad gateway" in str(ctx.value)


@pytest.mark.parametrize("status", sorted(NON_RETRYABLE_HTTP_STATUSES))
def test_sglang_backend_marks_deterministic_4xx_non_retryable(status):
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=3,
        http=FakeHttp(response=FakeResponse(status, text="rejected")),
    )

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate(b"{}")

    assert ctx.value.error_code == NON_RETRYABLE_HTTP_ERROR_CODE
    assert ctx.value.retryable is False
    assert str(status) in str(ctx.value)


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_sglang_backend_keeps_429_and_5xx_retryable(status):
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=3,
        http=FakeHttp(response=FakeResponse(status, text="try again")),
    )

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate(b"{}")

    assert ctx.value.error_code == "tts_upstream_http_error"
    assert ctx.value.retryable is True
    assert str(status) in str(ctx.value)


@pytest.mark.parametrize(
    ("raised", "error_code"),
    [
        (requests.Timeout("read timed out"), "tts_upstream_timeout"),
        (requests.ConnectionError("refused"), "tts_upstream_http_error"),
    ],
)
def test_sglang_backend_maps_transport_errors(raised, error_code):
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=1,
        http=FakeHttp(response=raised),
    )

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate(b"{}")

    assert ctx.value.error_code == error_code
    assert ctx.value.retryable is True


def test_build_backend_uses_sglang_settings():
    env = SimpleNamespace(
        sglang_url="http://127.0.0.1:8000/v1/audio/speech",
        sglang_timeout_seconds=120,
        sglang_max_attempts=2,
    )

    backend = build_backend(env)

    assert isinstance(backend, SglangBackend)
    assert backend.url == env.sglang_url
    assert backend.timeout_seconds == 120
    assert backend.max_attempts == 2
    assert backend.ceiling_max_attempts == 2
    assert backend.name == "sglang"
    assert isinstance(backend.http, requests.Session)
    for prefix in ("http://", "https://"):
        adapter = backend.http.get_adapter(prefix + "127.0.0.1:8000")
        assert adapter._pool_connections == 32
        assert adapter._pool_maxsize == 1024


def test_build_backend_uses_configured_ceiling_max_attempts():
    env = SimpleNamespace(
        sglang_url="http://127.0.0.1:8000/v1/audio/speech",
        sglang_timeout_seconds=120,
        sglang_max_attempts=3,
        sglang_ceiling_max_attempts=4,
    )

    backend = build_backend(env)

    assert backend.ceiling_max_attempts == 4


def test_build_backend_scales_session_pool_maxsize_above_default():
    env = SimpleNamespace(
        sglang_url="http://127.0.0.1:8000/v1/audio/speech",
        sglang_timeout_seconds=120,
        sglang_max_attempts=2,
        max_concurrent_tasks=2048,
    )

    backend = build_backend(env)

    assert isinstance(backend.http, requests.Session)
    adapter = backend.http.get_adapter("http://127.0.0.1:8000")
    assert adapter._pool_connections == 32
    assert adapter._pool_maxsize == 2048


def test_pooled_session_ignores_upstream_set_cookie_and_stays_stateless():
    """上游返回 Set-Cookie 时不写入共享 Session，后续请求也不携带 Cookie。"""

    class FakeRaw:
        def __init__(self):
            self._original_response = SimpleNamespace(msg=http.client.HTTPMessage())
            self._original_response.msg["Set-Cookie"] = "sid=leaked; Path=/"

    class FakeAdapter(BaseAdapter):
        def __init__(self):
            self.requests = []

        def send(self, request, **kwargs):
            self.requests.append(request)
            response = Response()
            response.status_code = 200
            response.headers["Set-Cookie"] = "sid=leaked; Path=/"
            response.raw = FakeRaw()
            response._content = b"ok"
            response._content_consumed = True
            response.request = request
            response.url = request.url
            return response

        def close(self):
            pass

    session = build_pooled_session()
    adapter = FakeAdapter()
    session.mount("http://", adapter)

    first = session.post("http://upstream.test/v1/audio/speech", data=b"{}")
    second = session.post("http://upstream.test/v1/audio/speech", data=b"{}")

    assert first.status_code == second.status_code == 200
    assert len(session.cookies) == 0
    assert "Cookie" not in second.request.headers
    assert adapter.requests[1].headers.get("Cookie") is None


def test_sglang_backend_close_closes_underlying_session():
    class ClosingHttp(FakeHttp):
        def __init__(self):
            super().__init__()
            self.closed = False

        def close(self):
            self.closed = True

    http = ClosingHttp()
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=1,
        http=http,
    )

    backend.close()

    assert http.closed is True
