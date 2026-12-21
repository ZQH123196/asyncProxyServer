"""上游透传单测：原始请求体原样转发，错误映射保持不变。"""

from types import SimpleNamespace

import pytest
import requests

from tts_backends import SglangBackend, TtsBackendError, build_backend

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
    audio = backend.generate({"model": "另一个名字", "input": "你好"}, raw_body)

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
        failing.generate({"input": "你好"}, b"{}")
    assert ctx.value.error_code == "tts_upstream_http_error"
    assert "502" in str(ctx.value)
    assert "bad gateway" in str(ctx.value)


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
        backend.generate({"input": "你好"}, b"{}")

    assert ctx.value.error_code == error_code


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
    assert backend.name == "sglang"
    assert isinstance(backend.http, requests.Session)
    for prefix in ("http://", "https://"):
        adapter = backend.http.get_adapter(prefix + "127.0.0.1:8000")
        assert adapter._pool_connections == 32
        assert adapter._pool_maxsize == 1024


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
