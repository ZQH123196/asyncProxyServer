"""主流程不按 model 路由：所有请求体原样交给同一透传后端，再走质检/重试/opus 落盘。"""

import asyncio
import io
import json
import wave

import pytest

from tts_backends import TtsBackendError


def _tiny_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


class RecordingBackend:
    def __init__(self, name: str = "sglang", *, wav_bytes: bytes = b"", max_attempts: int = 1, error: Exception | None = None):
        self.name = name
        self.max_attempts = max_attempts
        self.wav_bytes = wav_bytes
        self.error = error
        self.calls: list[tuple[dict, bytes]] = []

    def generate(self, body_json, raw_body):
        self.calls.append((body_json, raw_body))
        if self.error is not None:
            raise self.error
        return self.wav_bytes


def test_run_tts_task_passes_every_model_raw_body_through_without_routing(isolated_main, monkeypatch):
    main = isolated_main
    wav_bytes = _tiny_wav()
    encoded: list[str] = []

    def fake_encode(wav_path, opus_path):
        assert open(wav_path, "rb").read() == wav_bytes
        with open(opus_path, "wb") as stream:
            stream.write(b"OggS-fake-opus")
        encoded.append(opus_path)

    monkeypatch.setattr(main, "_encode_opus", fake_encode)
    backend = RecordingBackend(wav_bytes=wav_bytes)
    monkeypatch.setattr(main, "_TTS_BACKEND", backend)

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
        before = len(backend.calls)
        result = main._run_tts_task(task_id, raw_body)

        assert result == f"/download/{task_id}.opus"
        assert len(backend.calls) == before + 1
        passed_body, passed_raw = backend.calls[-1]
        assert passed_body == body
        assert passed_raw == raw_body
    assert len(encoded) == len(cases)


def test_run_tts_task_respects_backend_max_attempts_without_duplicate_synthesis(isolated_main, monkeypatch):
    main = isolated_main
    backend = RecordingBackend(
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    monkeypatch.setattr(main, "_TTS_BACKEND", backend)

    with pytest.raises(RuntimeError, match="连续 1 次失败"):
        main._run_tts_task(
            "t-single-attempt",
            json.dumps({"model": "ZONOS3-Mini", "input": "你好", "language": "Chinese"}).encode(),
        )

    assert len(backend.calls) == 1


def test_backend_error_code_reaches_task_record(isolated_main, monkeypatch):
    main = isolated_main
    backend = RecordingBackend(
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    monkeypatch.setattr(main, "_TTS_BACKEND", backend)

    async def scenario():
        await main._TASKS_EXECUTOR.submit(
            "t-error-code",
            json.dumps({"model": "Ming-3.0-tts-0.5B", "input": "你好", "language": "Chinese"}).encode(),
        )
        return await main._TASKS_EXECUTOR.wait("t-error-code")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "tts_upstream_timeout"
