"""主流程不按 model 路由：所有请求体原样交给同一透传后端，再走质检/重试/opus 落盘。"""

import asyncio
import io
import json
import wave

import pytest

from tts_backends import (
    NON_RETRYABLE_HTTP_ERROR_CODE,
    SglangBackend,
    TtsBackendError,
)
from tts_pipeline import TtsPipeline
from tts_quality import (
    TtsQualityError,
    assess_wav_file,
    strip_quality_ceiling,
)


def _tiny_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


def _wav_of_seconds(seconds: float, sample_rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buffer.getvalue()


class RecordingBackend:
    def __init__(
        self,
        name: str = "sglang",
        *,
        wav_bytes: bytes = b"",
        max_attempts: int = 1,
        error: Exception | None = None,
    ):
        self.name = name
        self.max_attempts = max_attempts
        self.wav_bytes = wav_bytes
        self.error = error
        self.calls: list[bytes] = []

    def generate(self, raw_body):
        self.calls.append(raw_body)
        if self.error is not None:
            raise self.error
        return self.wav_bytes

    def close(self):
        pass


class _FakeStore:
    """最小产物存储假实现：只记录读写调用，不落盘。"""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.written_text: list[tuple[str, str]] = []
        self.written_wav: list[tuple[str, bytes]] = []
        self.encoded: list[tuple[str, str]] = []

    def write_input_text(self, task_id: str, text: str):
        self.written_text.append((task_id, text))
        path = self.root / f"{task_id}.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def write_wav(self, task_id: str, audio_content: bytes):
        self.written_wav.append((task_id, audio_content))
        path = self.root / f"{task_id}.wav"
        path.write_bytes(audio_content)
        return path

    def wav_path(self, task_id: str):
        return self.root / f"{task_id}.wav"

    def opus_path(self, task_id: str):
        return self.root / f"{task_id}.opus"

    def delete_wav(self, task_id: str) -> bool:
        path = self.wav_path(task_id)
        if not path.exists():
            return False
        path.unlink()
        return True

    @staticmethod
    def download_url(opus_name: str):
        return f"/download/{opus_name}"


def _pipeline(tmp_path, backend, *, assess=None, encode=None):
    import threading

    store = _FakeStore(tmp_path)
    pipeline = TtsPipeline(
        backend=backend,
        artifact_store=store,
        encode_semaphore=threading.Semaphore(2),
        opus_compression_level=5,
        assess_wav=assess,
        encode=encode,
    )
    return pipeline, store


def _fake_encoder(opus_paths: list[str]):
    def fake_encode(wav_path: str, opus_path: str) -> None:
        with open(opus_path, "wb") as stream:
            stream.write(b"OggS-fake-opus")
        opus_paths.append(opus_path)

    return fake_encode


def test_pipeline_passes_every_model_raw_body_through_without_routing(tmp_path):
    wav_bytes = _tiny_wav()
    encoded: list[str] = []
    backend = RecordingBackend(wav_bytes=wav_bytes)
    pipeline, store = _pipeline(
        tmp_path,
        backend,
        encode=_fake_encoder(encoded),
    )

    cases = [
        "MOSS-TTS-v1.5",
        "MOSS-TTS-Local-Transformer-v1.5",
        "ZONOS3-Mini",
        "Ming-3.0-tts-0.5B",
        None,
    ]
    for index, model in enumerate(cases):
        body = {"input": "你好", "language": "Chinese", "references": []}
        if model is not None:
            body["model"] = model
        raw_body = json.dumps(body, ensure_ascii=False).encode()
        task_id = f"t-passthrough-{index}"

        result = pipeline.execute(task_id, raw_body)

        assert result == f"/download/{task_id}.opus"
        assert backend.calls[-1] == raw_body
    assert len(encoded) == len(cases)


def test_pipeline_respects_backend_max_attempts_without_duplicate_synthesis(tmp_path):
    backend = RecordingBackend(
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    pipeline, _ = _pipeline(tmp_path, backend)

    with pytest.raises(RuntimeError, match="连续 1 次失败") as ctx:
        pipeline.execute(
            "t-single-attempt",
            json.dumps({"model": "ZONOS3-Mini", "input": "你好", "language": "Chinese"}).encode(),
        )

    assert isinstance(ctx.value, TtsQualityError)
    assert backend.calls and len(backend.calls) == 1


def test_backend_error_code_reaches_task_record(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    backend = RecordingBackend(
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", backend)

    async def scenario():
        await runtime.executor.submit(
            "t-error-code",
            json.dumps({"model": "Ming-3.0-tts-0.5B", "input": "你好", "language": "Chinese"}).encode(),
        )
        return await runtime.executor.wait("t-error-code")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "tts_upstream_timeout"


def test_unmapped_quality_reason_keeps_runtime_error_code_in_task_record(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    backend = RecordingBackend(wav_bytes=_tiny_wav(), max_attempts=1)
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", backend)
    monkeypatch.setattr(
        runtime.tts_pipeline,
        "_assess_wav",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "原文无有效字符，无法校验",
            "reason": "invalid_content",
        },
    )

    async def scenario():
        await runtime.executor.submit(
            "t-quality-unmapped",
            json.dumps({"input": "你好"}).encode(),
        )
        return await runtime.executor.wait("t-quality-unmapped")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "RuntimeError"


def test_plain_exception_keeps_runtime_error_code_in_task_record(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    backend = RecordingBackend(
        max_attempts=1,
        error=ValueError("bad upstream payload"),
    )
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", backend)

    async def scenario():
        await runtime.executor.submit(
            "t-plain-error",
            json.dumps({"input": "你好"}).encode(),
        )
        return await runtime.executor.wait("t-plain-error")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "RuntimeError"


class _FixedHttp:
    def __init__(self, status_code: int, text: str = "upstream error") -> None:
        self.status_code = status_code
        self.text = text
        self.calls = 0

    def post(self, url, **kwargs):
        self.calls += 1
        return type(
            "Response",
            (),
            {"status_code": self.status_code, "text": self.text, "content": b""},
        )()


def test_pipeline_does_not_retry_deterministic_4xx_upstream_error(tmp_path):
    http = _FixedHttp(400, "bad request")
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=3,
        http=http,
    )
    pipeline, _ = _pipeline(tmp_path, backend)

    with pytest.raises(RuntimeError) as ctx:
        pipeline.execute("t-400", json.dumps({"input": "你好"}).encode())

    assert http.calls == 1
    assert ctx.value.error_code == NON_RETRYABLE_HTTP_ERROR_CODE
    assert "400" in str(ctx.value)


@pytest.mark.parametrize("status", [429, 502])
def test_pipeline_retries_429_and_5xx_up_to_max_attempts(tmp_path, status):
    http = _FixedHttp(status)
    backend = SglangBackend(
        url="http://sglang:8000/v1/audio/speech",
        timeout_seconds=60,
        max_attempts=3,
        http=http,
    )
    pipeline, _ = _pipeline(tmp_path, backend)

    with pytest.raises(RuntimeError) as ctx:
        pipeline.execute(f"t-{status}", json.dumps({"input": "你好"}).encode())

    assert http.calls == 3
    assert ctx.value.error_code == "tts_upstream_http_error"


def test_pipeline_caps_ceiling_reached_attempts_at_configured_limit(tmp_path):
    backend = RecordingBackend(wav_bytes=_tiny_wav(), max_attempts=5)
    pipeline, _ = _pipeline(
        tmp_path,
        backend,
        assess=lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        },
        encode=_fake_encoder([]),
    )

    with pytest.raises(RuntimeError) as ctx:
        pipeline.execute(
            "t-ceiling-cap",
            json.dumps({"input": "你好", "quality_ceiling_sec": 1.0}).encode(),
        )

    assert len(backend.calls) == 2
    assert ctx.value.error_code == "tts_audio_quality_ceiling_reached"


def test_pipeline_ceiling_attempt_cap_can_be_configured(tmp_path):
    backend = RecordingBackend(wav_bytes=_tiny_wav(), max_attempts=5)
    backend.ceiling_max_attempts = 1
    pipeline, _ = _pipeline(
        tmp_path,
        backend,
        assess=lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        },
        encode=_fake_encoder([]),
    )

    with pytest.raises(RuntimeError):
        pipeline.execute(
            "t-ceiling-one",
            json.dumps({"input": "你好", "quality_ceiling_sec": 1.0}).encode(),
        )

    assert len(backend.calls) == 1


def test_strip_quality_ceiling_preserves_bytes_and_removes_field():
    with_field = {
        "model": "MOSS-TTS-v1.5",
        "input": "力量167，敏捷120",
        "language": "Chinese",
        "max_new_tokens": 751,
        "quality_ceiling_sec": 60.08,
    }
    raw_body = json.dumps(with_field, ensure_ascii=False).encode()

    parsed = strip_quality_ceiling(raw_body)

    expected = {key: value for key, value in with_field.items() if key != "quality_ceiling_sec"}
    assert parsed.input_text == "力量167，敏捷120"
    assert parsed.ceiling_sec == 60.08
    assert json.loads(parsed.upstream_raw_body) == expected
    assert b"quality_ceiling_sec" not in parsed.upstream_raw_body
    assert "力量167，敏捷120".encode("utf-8") in parsed.upstream_raw_body

    without_field = json.dumps({"input": "你好", "model": "任意"}, ensure_ascii=False).encode()
    passthrough = strip_quality_ceiling(without_field)
    assert passthrough.ceiling_sec is None
    assert passthrough.upstream_raw_body is without_field


def test_pipeline_strips_quality_ceiling_sec_before_upstream(tmp_path):
    wav_bytes = _tiny_wav()
    backend = RecordingBackend(wav_bytes=wav_bytes)
    quality_calls: list[tuple[str, float | None]] = []

    def fake_validate(wav_path, text, ceiling_sec=None):
        quality_calls.append((text, ceiling_sec))
        return {"passed": True, "diag": "正常", "reason": "normal"}

    pipeline, _ = _pipeline(
        tmp_path,
        backend,
        assess=fake_validate,
        encode=_fake_encoder([]),
    )
    body = {
        "model": "MOSS-TTS-v1.5",
        "input": "力量167，敏捷120",
        "language": "Chinese",
        "max_new_tokens": 751,
        "quality_ceiling_sec": 60.08,
    }
    raw_body = json.dumps(body, ensure_ascii=False).encode()

    result = pipeline.execute("t-ceiling-field", raw_body)

    assert result == "/download/t-ceiling-field.opus"
    passed_raw = backend.calls[-1]
    expected = {key: value for key, value in body.items() if key != "quality_ceiling_sec"}
    assert json.loads(passed_raw) == expected
    assert b"quality_ceiling_sec" not in passed_raw
    assert "力量167，敏捷120".encode("utf-8") in passed_raw
    assert quality_calls == [("力量167，敏捷120", 60.08)]


def test_quality_failure_error_code_reaches_task_record(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    backend = RecordingBackend(wav_bytes=_tiny_wav(), max_attempts=1)
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", backend)
    monkeypatch.setattr(
        runtime.tts_pipeline,
        "_assess_wav",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        },
    )

    async def scenario():
        await runtime.executor.submit(
            "t-quality-ceiling",
            json.dumps(
                {
                    "model": "MOSS-TTS-v1.5",
                    "input": "你好",
                    "language": "Chinese",
                    "quality_ceiling_sec": 60.08,
                }
            ).encode(),
        )
        return await runtime.executor.wait("t-quality-ceiling")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "tts_audio_quality_ceiling_reached"
    assert "达到上限" in record.error


def test_completed_status_response_includes_audio_duration_sec(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    backend = RecordingBackend(wav_bytes=_wav_of_seconds(0.5), max_attempts=1)
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", backend)
    monkeypatch.setattr(
        runtime.tts_pipeline,
        "_encode",
        lambda wav_path, opus_path: open(opus_path, "wb").write(b"OggS"),
    )

    async def scenario():
        await runtime.executor.submit("t-duration", json.dumps({"input": "你好"}).encode())
        record = await asyncio.wait_for(runtime.executor.wait("t-duration"), timeout=5)
        single = await runtime.ws_operations["query"](
            "q-1", {"task_id": "t-duration"}, None
        )
        batch = await runtime.ws_operations["queryBatch"](
            "q-2",
            {},
            json.dumps({"task_ids": ["t-duration"]}).encode(),
        )
        return record, single["text"], batch["text"]

    record, single, batch = asyncio.run(scenario())
    mapping = runtime.query_task("t-duration")

    for item in (mapping, record.as_mapping(), single, batch["results"][0]):
        assert item["status"] == "success"
        assert item["audio_duration_sec"] == pytest.approx(0.5, abs=0.02)


def test_assess_wav_file_enforces_rules_for_short_audio(tmp_path):
    short_wav = tmp_path / "short.wav"
    short_wav.write_bytes(_wav_of_seconds(2.0))

    # 上限 ceiling_sec ≤ 3s 时触顶也必须判失败，不能被短音频免检绕过。
    ceiling = assess_wav_file(str(short_wav), "啊" * 4, ceiling_sec=1.0)
    assert ceiling["passed"] is False
    assert ceiling["reason"] == "ceiling_reached"
    assert "达到上限" in ceiling["diag"]

    # 正常短文本的短音频：≤3s 只免于拉伸误判，仍须先通过空音频/上限/挤碎判断。
    short_3s = tmp_path / "short_3s.wav"
    short_3s.write_bytes(_wav_of_seconds(3.0))
    normal_short = assess_wav_file(str(short_3s), "啊" * 4)
    assert normal_short["passed"] is True
    assert normal_short["reason"] == "normal"

    # 长文本挤碎到 ≤3s 必须判失败。
    crushed_wav = tmp_path / "crushed.wav"
    crushed_wav.write_bytes(_wav_of_seconds(1.0))
    crushed = assess_wav_file(str(crushed_wav), "啊" * 100)
    assert crushed["passed"] is False
    assert crushed["reason"] == "crush"

    # 0 秒空音频必须判失败。
    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(_wav_of_seconds(0.0))
    empty = assess_wav_file(str(empty_wav), "你好")
    assert empty["passed"] is False
    assert empty["reason"] == "empty_audio"

    long_wav = tmp_path / "long.wav"
    long_wav.write_bytes(_wav_of_seconds(4.0))

    stretched = assess_wav_file(str(long_wav), "啊" * 4)
    assert stretched["passed"] is False
    assert stretched["reason"] == "stretch"

    ceiling_long = assess_wav_file(str(long_wav), "啊" * 4, ceiling_sec=4.0)
    assert ceiling_long["passed"] is False
    assert ceiling_long["reason"] == "ceiling_reached"
    assert "达到上限" in ceiling_long["diag"]
    assert "拉伸" not in ceiling_long["diag"]
