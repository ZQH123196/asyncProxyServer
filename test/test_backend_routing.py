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


def _wav_of_seconds(seconds: float, sample_rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(b"\x00\x00" * int(seconds * sample_rate))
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


def test_run_tts_task_strips_quality_ceiling_sec_before_upstream(isolated_main, monkeypatch):
    main = isolated_main
    wav_bytes = _tiny_wav()

    def fake_encode(wav_path, opus_path):
        with open(opus_path, "wb") as stream:
            stream.write(b"OggS-fake-opus")

    monkeypatch.setattr(main, "_encode_opus", fake_encode)
    backend = RecordingBackend(wav_bytes=wav_bytes)
    monkeypatch.setattr(main, "_TTS_BACKEND", backend)
    quality_calls: list[tuple[str, float | None]] = []

    def fake_validate(wav_path, text, ceiling_sec=None):
        quality_calls.append((text, ceiling_sec))
        return {"passed": True, "diag": "正常", "reason": "normal"}

    monkeypatch.setattr(main, "_validate_tts_audio_quality", fake_validate)

    body = {
        "model": "MOSS-TTS-v1.5",
        "input": "力量167，敏捷120",
        "language": "Chinese",
        "max_new_tokens": 751,
        "quality_ceiling_sec": 60.08,
    }
    raw_body = json.dumps(body, ensure_ascii=False).encode()
    result = main._run_tts_task("t-ceiling-field", raw_body)

    assert result == "/download/t-ceiling-field.opus"
    passed_body, passed_raw = backend.calls[-1]
    expected = {key: value for key, value in body.items() if key != "quality_ceiling_sec"}
    assert passed_body == expected
    assert "quality_ceiling_sec" not in passed_body
    assert json.loads(passed_raw) == expected
    assert b"quality_ceiling_sec" not in passed_raw
    assert "力量167，敏捷120".encode("utf-8") in passed_raw
    assert quality_calls == [("力量167，敏捷120", 60.08)]


def test_quality_failure_error_code_reaches_task_record(isolated_main, monkeypatch):
    main = isolated_main
    backend = RecordingBackend(wav_bytes=_tiny_wav(), max_attempts=1)
    monkeypatch.setattr(main, "_TTS_BACKEND", backend)
    monkeypatch.setattr(
        main,
        "_validate_tts_audio_quality",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        },
    )

    async def scenario():
        await main._TASKS_EXECUTOR.submit(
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
        return await main._TASKS_EXECUTOR.wait("t-quality-ceiling")

    record = asyncio.run(scenario())

    assert record.status == "failed"
    assert record.error_code == "tts_audio_quality_ceiling_reached"
    assert "达到上限" in record.error


def test_validate_tts_audio_quality_enforces_rules_for_short_audio(isolated_main, tmp_path):
    main = isolated_main
    short_wav = tmp_path / "short.wav"
    short_wav.write_bytes(_wav_of_seconds(2.0))

    # 上限 ceiling_sec ≤ 3s 时触顶也必须判失败，不能被短音频免检绕过。
    ceiling = main._validate_tts_audio_quality(
        str(short_wav), "啊" * 4, ceiling_sec=1.0
    )
    assert ceiling["passed"] is False
    assert ceiling["reason"] == "ceiling_reached"
    assert "达到上限" in ceiling["diag"]

    # 正常短文本的短音频：≤3s 只免于拉伸误判，仍须先通过空音频/上限/挤碎判断。
    short_3s = tmp_path / "short_3s.wav"
    short_3s.write_bytes(_wav_of_seconds(3.0))
    normal_short = main._validate_tts_audio_quality(str(short_3s), "啊" * 4)
    assert normal_short["passed"] is True
    assert normal_short["reason"] == "normal"

    # 长文本挤碎到 ≤3s 必须判失败。
    crushed_wav = tmp_path / "crushed.wav"
    crushed_wav.write_bytes(_wav_of_seconds(1.0))
    crushed = main._validate_tts_audio_quality(str(crushed_wav), "啊" * 100)
    assert crushed["passed"] is False
    assert crushed["reason"] == "crush"

    # 0 秒空音频必须判失败。
    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(_wav_of_seconds(0.0))
    empty = main._validate_tts_audio_quality(str(empty_wav), "你好")
    assert empty["passed"] is False
    assert empty["reason"] == "empty_audio"

    long_wav = tmp_path / "long.wav"
    long_wav.write_bytes(_wav_of_seconds(4.0))

    stretched = main._validate_tts_audio_quality(str(long_wav), "啊" * 4)
    assert stretched["passed"] is False
    assert stretched["reason"] == "stretch"

    ceiling_long = main._validate_tts_audio_quality(
        str(long_wav), "啊" * 4, ceiling_sec=4.0
    )
    assert ceiling_long["passed"] is False
    assert ceiling_long["reason"] == "ceiling_reached"
    assert "达到上限" in ceiling_long["diag"]
    assert "拉伸" not in ceiling_long["diag"]
