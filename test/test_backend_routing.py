"""主流程按 model 路由到对应后端，并沿用同一套质检/重试/opus 落盘路径。"""

import asyncio
import io
import json
import wave

import pytest

from tts_backends import BackendSet, TtsBackendError


def _tiny_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


class RecordingBackend:
    def __init__(self, name: str, *, wav_bytes: bytes = b"", max_attempts: int = 1, error: Exception | None = None):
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


def _backend_set(sglang, zonos3, ming) -> BackendSet:
    return BackendSet(sglang=sglang, zonos3=zonos3, ming=ming)


def test_run_tts_task_routes_by_request_model_and_encodes_opus(isolated_main, monkeypatch):
    main = isolated_main
    wav_bytes = _tiny_wav()
    encoded: list[str] = []

    def fake_encode(wav_path, opus_path):
        assert open(wav_path, "rb").read() == wav_bytes
        with open(opus_path, "wb") as stream:
            stream.write(b"OggS-fake-opus")
        encoded.append(opus_path)

    monkeypatch.setattr(main, "_encode_opus", fake_encode)
    cases = [
        ("MOSS-TTS-v1.5", "sglang"),
        ("ZONOS3-Mini", "zonos3"),
        ("Ming-3.0-tts-0.5B", "ming"),
        (None, "sglang"),
    ]
    for index, (model, expected_backend) in enumerate(cases):
        backends = {
            "sglang": RecordingBackend("sglang", wav_bytes=wav_bytes),
            "zonos3": RecordingBackend("zonos3", wav_bytes=wav_bytes),
            "ming": RecordingBackend("ming", wav_bytes=wav_bytes),
        }
        monkeypatch.setattr(main, "_TTS_BACKENDS", _backend_set(**backends))

        body = {"input": "你好", "language": "cmn", "references": []}
        if model is not None:
            body["model"] = model
        result = main._run_tts_task(f"t-route-{index}", json.dumps(body, ensure_ascii=False).encode())

        assert result == f"/download/t-route-{index}.opus"
        assert len(backends[expected_backend].calls) == 1
        for name, backend in backends.items():
            if name != expected_backend:
                assert backend.calls == []
    assert len(encoded) == len(cases)


def test_run_tts_task_respects_backend_max_attempts_without_duplicate_synthesis(isolated_main, monkeypatch):
    main = isolated_main
    backend = RecordingBackend(
        "zonos3",
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    monkeypatch.setattr(
        main,
        "_TTS_BACKENDS",
        _backend_set(
            sglang=RecordingBackend("sglang"),
            zonos3=backend,
            ming=RecordingBackend("ming"),
        ),
    )

    with pytest.raises(RuntimeError, match="连续 1 次失败"):
        main._run_tts_task(
            "t-single-attempt",
            json.dumps({"model": "ZONOS3-Mini", "input": "你好", "language": "cmn"}).encode(),
        )

    assert len(backend.calls) == 1


def test_backend_error_code_reaches_task_record(isolated_main, monkeypatch):
    main = isolated_main
    backend = RecordingBackend(
        "zonos3",
        max_attempts=1,
        error=TtsBackendError("upstream timeout", "tts_upstream_timeout"),
    )
    monkeypatch.setattr(
        main,
        "_TTS_BACKENDS",
        _backend_set(
            sglang=RecordingBackend("sglang"),
            zonos3=backend,
            ming=RecordingBackend("ming"),
        ),
    )

    async def scenario():
        await main._TASKS_EXECUTOR.submit(
            "t-error-code",
            json.dumps({"model": "ZONOS3-Mini", "input": "你好", "language": "cmn"}).encode(),
        )
        return await main._TASKS_EXECUTOR.wait("t-error-code")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "tts_upstream_timeout"
