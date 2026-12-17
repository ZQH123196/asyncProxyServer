"""多后端适配层单测：语言映射、参考音解码、请求形状、轮询与错误映射。

所有 HTTP 与等待都用替身：不连真实 Zonos / Win_AI_Server，也不真实 sleep。
"""

import base64
import json

import pytest
import requests

from tts_backends import (
    BackendSet,
    MingBackend,
    SglangBackend,
    TtsBackendError,
    ZonosBackend,
    build_ming_submission,
    build_zonos_submission,
    parse_reference_data_url,
    to_ming_language,
    to_zonos_language,
)

WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
# trans_app 把 >256 KB 的参考音转 opus 后仍写 data:audio/wav；这里造一段 Ogg Opus 头。
OPUS_BYTES = b"OggS\x00\x02" + b"\x00" * 20 + b"OpusHead" + b"\x00" * 16


def _data_url(data: bytes, mime: str = "audio/wav") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class FakeResponse:
    def __init__(self, status_code: int = 200, *, json_data=None, content: bytes = b"", text: str | None = None, headers=None):
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        if text is not None:
            self.text = text
        elif json_data is not None:
            self.text = json.dumps(json_data, ensure_ascii=False)
        else:
            self.text = content.decode("utf-8", errors="replace")
        self.headers = headers or {}

    def json(self):
        if self._json_data is None:
            raise ValueError("not json")
        return self._json_data


class FakeHttp:
    """按调用顺序返回响应；列表耗尽后重复最后一项（用于持续 running 的轮询）。"""

    def __init__(self, post_responses=None, get_responses=None):
        self.calls: list[tuple[str, str, dict]] = []
        self._queues = {
            "POST": list(post_responses or []),
            "GET": list(get_responses or []),
        }

    def _next(self, method: str):
        queue = self._queues[method]
        if not queue:
            raise AssertionError(f"没有为 {method} 准备响应")
        if len(queue) == 1:
            item = queue[0]
        else:
            item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._next("POST")

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self._next("GET")


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_ming(http, clock, *, timeout_seconds=60, poll_interval=0.5):
    return MingBackend(
        url="http://127.0.0.1:8101",
        timeout_seconds=timeout_seconds,
        concurrency=1,
        max_attempts=1,
        poll_interval_seconds=poll_interval,
        http=http,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _make_zonos(http, clock, *, timeout_seconds=60, poll_interval=0.5):
    return ZonosBackend(
        url="http://127.0.0.1:8101",
        timeout_seconds=timeout_seconds,
        concurrency=1,
        max_attempts=1,
        poll_interval_seconds=poll_interval,
        http=http,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def test_backend_set_routes_only_the_two_local_models_to_local_backends():
    sglang, zonos, ming = object(), object(), object()
    backends = BackendSet(sglang=sglang, zonos3=zonos, ming=ming)

    assert backends.for_model("ZONOS3-Mini") is zonos
    assert backends.for_model("Ming-3.0-tts-0.5B") is ming
    assert backends.for_model("MOSS-TTS-v1.5") is sglang
    assert backends.for_model("MOSS-TTSD-v1.0") is sglang
    assert backends.for_model(None) is sglang


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("zh-Hans", "zh-Hans"),
        ("zh-CN", "zh-Hans"),
        ("zh", "zh-Hans"),
        ("Chinese", "zh-Hans"),
        ("Mandarin", "zh-Hans"),
        ("cmn", "zh-Hans"),
    ],
)
def test_zonos_language_mapping(raw, expected):
    assert to_zonos_language(raw) == expected


def test_zonos_rejects_unsupported_language_before_submit():
    with pytest.raises(TtsBackendError) as ctx:
        to_zonos_language("en-US")

    assert ctx.value.error_code == "tts_invalid_request"
    assert "ZONOS3-Mini" in str(ctx.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("zh-Hans", "zh"),
        ("Chinese", "zh"),
        ("zh", "zh"),
        ("yue-Hant-HK", "yue"),
        ("en-US", "en"),
        ("ja-JP", "ja"),
        ("ko-KR", "ko"),
        ("de-DE", "de"),
        ("fr-FR", "fr"),
        ("es-ES", "es"),
    ],
)
def test_ming_language_mapping(raw, expected):
    assert to_ming_language(raw) == expected


def test_reference_data_url_sniffs_opus_even_when_declared_as_wav():
    # 怕的是：trans_app 转码后的 opus 仍标 audio/wav，Ming 按扩展名落盘后无法按正确后缀处理。
    raw, extension, mime = parse_reference_data_url(_data_url(OPUS_BYTES, "audio/wav"))

    assert raw == OPUS_BYTES
    assert (extension, mime) == ("opus", "audio/opus")


def test_reference_data_url_accepts_empty_media_type_with_base64_marker():
    encoded = base64.b64encode(OPUS_BYTES).decode("ascii")
    raw, extension, mime = parse_reference_data_url(f"data:;base64,{encoded}")

    assert raw == OPUS_BYTES
    assert (extension, mime) == ("opus", "audio/opus")


@pytest.mark.parametrize(
    "uri",
    [
        "not-a-data-url",
        "data:audio/wav;base64",
        "data:audio/wav,plain",
        "data:audio/wav;base64,!!!",
        "data:audio/wav;base64," + base64.b64encode(b"").decode(),
    ],
)
def test_invalid_reference_data_url_is_rejected(uri):
    with pytest.raises(TtsBackendError) as ctx:
        parse_reference_data_url(uri)

    assert ctx.value.error_code == "tts_invalid_reference"


def test_build_zonos_submission_uses_win_ai_model_and_reference_audio():
    submission = build_zonos_submission({
        "input": "你好，世界。",
        "language": "cmn",
        "references": [{"audio_path": _data_url(OPUS_BYTES, "audio/wav"), "text": "参考文本"}],
        "max_new_tokens": 10000,
    })

    assert json.loads(submission.request_json) == {
        "type": "tts",
        "options": {
            "model": "zonos3-mini",
            "text": "你好，世界。",
            "language": "zh-Hans",
        },
    }
    # ZONOS3-Mini 不接受 reference_texts；即便请求里带参考文本也不发送。
    assert "reference_texts" not in submission.payload["options"]
    assert submission.filename == "reference.opus"
    assert submission.mime_type == "audio/opus"
    assert submission.audio_bytes == OPUS_BYTES


def test_build_zonos_submission_without_reference_has_no_file():
    submission = build_zonos_submission({"input": "你好。", "language": "zh-Hans"})

    assert json.loads(submission.request_json) == {
        "type": "tts",
        "options": {
            "model": "zonos3-mini",
            "text": "你好。",
            "language": "zh-Hans",
        },
    }
    assert submission.filename is None
    assert submission.audio_bytes is None


def test_zonos_generate_submits_multipart_polls_and_downloads_wav():
    clock = FakeClock()
    job_id = "01ZONOS"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(200, json_data={"job_id": job_id, "status": "queued"}),
            FakeResponse(200, json_data={"job_id": job_id, "status": "running"}),
            FakeResponse(
                200,
                json_data={
                    "job_id": job_id,
                    "status": "succeeded",
                    "links": {"artifacts": {"audio.wav": f"/v1/jobs/{job_id}/artifacts/audio.wav"}},
                },
            ),
            FakeResponse(200, content=WAV_BYTES),
        ],
    )
    backend = _make_zonos(http, clock)

    audio = backend.generate(
        {
            "input": "第一章。",
            "language": "cmn",
            "references": [{"audio_path": _data_url(OPUS_BYTES, "audio/wav"), "text": ""}],
        },
        b"{}",
    )

    assert audio == WAV_BYTES
    assert [call[0] for call in http.calls] == ["POST", "GET", "GET", "GET", "GET"]
    _, submit_url, submit_kwargs = http.calls[0]
    assert submit_url == "http://127.0.0.1:8101/v1/jobs"
    assert submit_kwargs["data"]["request"] == json.dumps(
        {
            "type": "tts",
            "options": {"model": "zonos3-mini", "text": "第一章。", "language": "zh-Hans"},
        },
        ensure_ascii=False,
    )
    filename, file_bytes, mime = submit_kwargs["files"]["reference_audio"]
    assert (filename, file_bytes, mime) == ("reference.opus", OPUS_BYTES, "audio/opus")
    assert [call[1] for call in http.calls[1:]] == [
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}/artifacts/audio.wav",
    ]
    assert clock.sleeps == [0.5, 0.5]


def test_zonos_generate_falls_back_to_default_artifact_url():
    clock = FakeClock()
    job_id = "01ZONOSFALLBACK"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(200, json_data={"job_id": job_id, "status": "succeeded", "links": {"artifacts": {}}}),
            FakeResponse(200, content=WAV_BYTES),
        ],
    )
    backend = _make_zonos(http, clock)

    audio = backend.generate({"input": "你好。", "language": "zh-Hans"}, b"{}")

    assert audio == WAV_BYTES
    assert http.calls[0][2]["json"] == {
        "type": "tts",
        "options": {"model": "zonos3-mini", "text": "你好。", "language": "zh-Hans"},
    }
    assert http.calls[-1][1] == f"http://127.0.0.1:8101/v1/jobs/{job_id}/artifacts/audio.wav"


def test_zonos_job_failure_maps_error_details():
    clock = FakeClock()
    job_id = "01ZONOSFAIL"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(
                200,
                json_data={
                    "job_id": job_id,
                    "status": "failed",
                    "error": {"code": "UNSUPPORTED_MODEL", "message": "not available", "stage": "tts"},
                },
            ),
        ],
    )
    backend = _make_zonos(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh-Hans"}, b"{}")

    message = str(ctx.value)
    assert ctx.value.error_code == "tts_upstream_job_failed"
    assert "ZONOS3" in message
    assert job_id in message
    assert "UNSUPPORTED_MODEL" in message
    assert "not available" in message


def test_zonos_poll_timeout_uses_fake_clock_and_never_sleeps_for_real():
    clock = FakeClock()
    job_id = "01ZONOSSLOW"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[FakeResponse(200, json_data={"job_id": job_id, "status": "running"})],
    )
    backend = _make_zonos(http, clock, timeout_seconds=2, poll_interval=1.0)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh-Hans"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_timeout"
    assert job_id in str(ctx.value)
    assert clock.sleeps == [1.0, 1.0]


def test_zonos_submit_http_error_maps_status_and_body():
    clock = FakeClock()
    http = FakeHttp(
        post_responses=[
            FakeResponse(
                422,
                text='{"code": "INVALID_INPUT", "message": "unsupported", "stage": "submission", "details": {"reason": "UNKNOWN_LANGUAGE"}}',
            )
        ]
    )
    backend = _make_zonos(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh-Hans"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_http_error"
    assert "422" in str(ctx.value)
    assert "INVALID_INPUT" in str(ctx.value)


def test_zonos_submit_timeout_maps_to_upstream_timeout():
    clock = FakeClock()
    http = FakeHttp(post_responses=[requests.Timeout("read timed out")])
    backend = _make_zonos(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好", "language": "zh-Hans"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_timeout"


def test_zonos_non_wav_download_is_rejected():
    clock = FakeClock()
    job_id = "01ZONOSBADWAV"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(200, json_data={"job_id": job_id, "status": "succeeded"}),
            FakeResponse(200, content=b'{"detail": "wrong"}'),
        ],
    )
    backend = _make_zonos(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好", "language": "zh-Hans"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_invalid_response"


def test_build_ming_submission_uses_multipart_fields_and_optional_reference_texts():
    submission = build_ming_submission({
        "input": "你好。",
        "language": "zh-Hans",
        "references": [{"audio_path": _data_url(OPUS_BYTES, "audio/wav"), "text": "参考文本"}],
    })

    assert json.loads(submission.request_json) == {
        "type": "tts",
        "options": {
            "text": "你好。",
            "language": "zh",
            "reference_texts": ["参考文本"],
        },
    }
    assert submission.filename == "reference.opus"
    assert submission.mime_type == "audio/opus"
    assert submission.audio_bytes == OPUS_BYTES


def test_build_ming_submission_omits_empty_reference_texts_and_allows_no_reference():
    with_empty_text = build_ming_submission({
        "input": "你好。",
        "language": "zh",
        "references": [{"audio_path": _data_url(WAV_BYTES), "text": ""}],
    })
    without_reference = build_ming_submission({"input": "你好。", "language": "zh"})

    assert "reference_texts" not in with_empty_text.payload["options"]
    assert with_empty_text.filename == "reference.wav"
    assert without_reference.filename is None
    assert without_reference.audio_bytes is None


def test_ming_generate_submits_polls_downloads_wav_and_uses_fake_sleep():
    clock = FakeClock()
    job_id = "01JOB"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(200, json_data={"job_id": job_id, "status": "queued"}),
            FakeResponse(200, json_data={"job_id": job_id, "status": "running"}),
            FakeResponse(
                200,
                json_data={
                    "job_id": job_id,
                    "status": "succeeded",
                    "links": {"artifacts": {"audio.wav": f"/v1/jobs/{job_id}/artifacts/audio.wav"}},
                },
            ),
            FakeResponse(200, content=WAV_BYTES),
        ],
    )
    backend = _make_ming(http, clock)

    audio = backend.generate({
        "input": "你好。",
        "language": "zh-Hans",
        "references": [{"audio_path": _data_url(OPUS_BYTES, "audio/wav"), "text": "参考文本"}],
    }, b"{}")

    assert audio == WAV_BYTES
    assert [call[0] for call in http.calls] == ["POST", "GET", "GET", "GET", "GET"]
    _, submit_url, submit_kwargs = http.calls[0]
    assert submit_url == "http://127.0.0.1:8101/v1/jobs"
    assert submit_kwargs["data"]["request"] == build_ming_submission({
        "input": "你好。",
        "language": "zh-Hans",
        "references": [{"audio_path": _data_url(OPUS_BYTES, "audio/wav"), "text": "参考文本"}],
    }).request_json
    filename, file_bytes, mime = submit_kwargs["files"]["reference_audio"]
    assert (filename, file_bytes, mime) == ("reference.opus", OPUS_BYTES, "audio/opus")
    assert [call[1] for call in http.calls[1:]] == [
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}",
        f"http://127.0.0.1:8101/v1/jobs/{job_id}/artifacts/audio.wav",
    ]
    assert clock.sleeps == [0.5, 0.5]


def test_ming_generate_without_reference_posts_json_body():
    clock = FakeClock()
    job_id = "01JOB2"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(200, json_data={"job_id": job_id, "status": "succeeded", "links": {"artifacts": {}}}),
            FakeResponse(200, content=WAV_BYTES),
        ],
    )
    backend = _make_ming(http, clock)

    backend.generate({"input": "你好。", "language": "zh"}, b"{}")

    _, submit_url, submit_kwargs = http.calls[0]
    assert submit_url == "http://127.0.0.1:8101/v1/jobs"
    assert submit_kwargs["json"] == {"type": "tts", "options": {"text": "你好。", "language": "zh"}}
    assert "files" not in submit_kwargs
    assert http.calls[-1][1] == f"http://127.0.0.1:8101/v1/jobs/{job_id}/artifacts/audio.wav"


def test_ming_job_failure_maps_error_details():
    clock = FakeClock()
    job_id = "01FAIL"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[
            FakeResponse(
                200,
                json_data={
                    "job_id": job_id,
                    "status": "failed",
                    "error": {"code": "MODEL_UNAVAILABLE", "message": "artifact missing", "stage": "load"},
                },
            ),
        ],
    )
    backend = _make_ming(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh"}, b"{}")

    message = str(ctx.value)
    assert ctx.value.error_code == "tts_upstream_job_failed"
    assert job_id in message
    assert "MODEL_UNAVAILABLE" in message
    assert "artifact missing" in message


def test_ming_poll_timeout_uses_fake_clock_and_never_sleeps_for_real():
    clock = FakeClock()
    job_id = "01SLOW"
    http = FakeHttp(
        post_responses=[FakeResponse(202, json_data={"job_id": job_id, "status": "queued"})],
        get_responses=[FakeResponse(200, json_data={"job_id": job_id, "status": "running"})],
    )
    backend = _make_ming(http, clock, timeout_seconds=2, poll_interval=1.0)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_timeout"
    assert job_id in str(ctx.value)
    assert "running" in str(ctx.value)
    assert clock.sleeps == [1.0, 1.0]


def test_ming_submit_http_error_maps_status_and_body():
    clock = FakeClock()
    http = FakeHttp(post_responses=[FakeResponse(422, text='{"error": {"code": "INVALID_INPUT"}}')])
    backend = _make_ming(http, clock)

    with pytest.raises(TtsBackendError) as ctx:
        backend.generate({"input": "你好。", "language": "zh"}, b"{}")

    assert ctx.value.error_code == "tts_upstream_http_error"
    assert "422" in str(ctx.value)
    assert "INVALID_INPUT" in str(ctx.value)


def test_sglang_backend_forwards_raw_body_and_maps_http_error():
    http = FakeHttp(post_responses=[FakeResponse(200, content=WAV_BYTES)])
    backend = SglangBackend(url="http://sglang:8000/v1/audio/speech", timeout_seconds=3600, max_attempts=3, http=http)

    raw_body = '{"input": "你好"}'.encode()
    audio = backend.generate({"input": "你好"}, raw_body)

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
        http=FakeHttp(post_responses=[FakeResponse(502, text="bad gateway")]),
    )
    with pytest.raises(TtsBackendError) as ctx:
        failing.generate({"input": "你好"}, b"{}")
    assert ctx.value.error_code == "tts_upstream_http_error"
    assert "502" in str(ctx.value)
