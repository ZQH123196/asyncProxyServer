"""TtsPipeline 深模块与质检新入口：纯依赖注入驱动完整流程。"""

import io
import json
import os
import threading
import wave

import pytest

from tts_quality import TtsQualityError, assess_wav_file, strip_quality_ceiling


def _wav_of_seconds(seconds: float, sample_rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buffer.getvalue()


class _Backend:
    name = "fake"
    max_attempts = 2

    def __init__(self, audio: bytes, error: Exception | None = None):
        self.audio = audio
        self.error = error
        self.calls: list[bytes] = []
        self.closed = False

    def generate(self, raw_body: bytes) -> bytes:
        self.calls.append(raw_body)
        if self.error:
            raise self.error
        return self.audio

    def close(self) -> None:
        self.closed = True


class _Store:
    def __init__(self, root):
        self.root = root
        self.texts = []
        self.wavs = []

    def write_input_text(self, task_id, text):
        self.texts.append((task_id, text))
        path = self.root / f"{task_id}.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def write_wav(self, task_id, content):
        self.wavs.append((task_id, content))
        path = self.root / f"{task_id}.wav"
        path.write_bytes(content)
        return path

    def wav_path(self, task_id):
        return self.root / f"{task_id}.wav"

    def opus_path(self, task_id):
        return self.root / f"{task_id}.opus"

    def delete_wav(self, task_id):
        path = self.wav_path(task_id)
        try:
            os.remove(path)
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def download_url(opus_name):
        return f"/download/{opus_name}"


def _make_pipeline(tmp_path, backend, *, assess=None, encode=None, events=None, semaphore=None):
    from tts_pipeline import TtsPipeline

    store = _Store(tmp_path)
    return TtsPipeline(
        backend=backend,
        artifact_store=store,
        encode_semaphore=semaphore or threading.Semaphore(1),
        opus_compression_level=5,
        on_event=(lambda e, **p: events.append((e, p))) if events is not None else None,
        assess_wav=assess,
        encode=encode or (lambda wav, opus: open(opus, "wb").write(b"OggS")),
    ), store


def test_pipeline_writes_text_wav_and_returns_quoted_download_path(tmp_path):
    audio = _wav_of_seconds(0.5)  # <=3s 短音频直接放行
    backend = _Backend(audio)
    events = []
    pipeline, store = _make_pipeline(tmp_path, backend, events=events)

    result = pipeline.execute("t-pipe", json.dumps({"input": "你好", "quality_ceiling_sec": 5}).encode())

    assert result == "/download/t-pipe.opus"
    assert store.texts == [("t-pipe", "你好")]
    assert store.wavs and store.wavs[0][1] == audio
    assert not (tmp_path / "t-pipe.wav").exists()
    assert (tmp_path / "t-pipe.opus").read_bytes() == b"OggS"
    assert (tmp_path / "t-pipe.txt").read_text(encoding="utf-8") == "你好"
    assert b"quality_ceiling_sec" not in backend.calls[0]
    event_names = [name for name, _ in events]
    assert event_names == [
        "task_start",
        "task_backend_selected",
        "quality_check_passed",
        "task_done",
    ]


def test_pipeline_retries_until_quality_passes(tmp_path):
    attempts = []

    def assess(wav_path, text, ceiling_sec=None):
        attempts.append(text)
        return {"passed": len(attempts) >= 2, "diag": "正常", "reason": "normal"}

    backend = _Backend(_wav_of_seconds(0.5))
    events = []
    pipeline, _ = _make_pipeline(tmp_path, backend, assess=assess, events=events)

    result = pipeline.execute("t-retry", b'{"input": "hi"}')

    assert result == "/download/t-retry.opus"
    assert len(attempts) == 2
    names = [name for name, _ in events]
    assert "quality_check_failed" in names
    assert "quality_check_passed" in names


def test_pipeline_failure_propagates_without_writing_terminal_logs(tmp_path):
    from tts_backends import TtsBackendError

    backend = _Backend(b"", error=TtsBackendError("upstream down", "tts_upstream_http_error"))
    backend.max_attempts = 1
    events = []
    pipeline, _ = _make_pipeline(tmp_path, backend, events=events)

    with pytest.raises(TtsQualityError) as ctx:
        pipeline.execute("t-fail", b'{"input": "hi"}')

    assert ctx.value.error_code == "tts_upstream_http_error"
    assert "task_failed" not in [name for name, _ in events]


def test_pipeline_encodes_under_semaphore_and_closes_backend(tmp_path):
    observed = []
    semaphore = threading.Semaphore(1)

    def encode(wav, opus):
        observed.append(semaphore._value)
        open(opus, "wb").write(b"OggS")

    backend = _Backend(_wav_of_seconds(0.5))
    pipeline, _ = _make_pipeline(tmp_path, backend, encode=encode, semaphore=semaphore)

    pipeline.execute("t-sem", b'{"input": "hi"}')

    # 在信号量已占用的临界区内编码：内部计数应为 0
    assert observed == [0]
    pipeline.close()
    assert backend.closed is True


def test_quality_error_keeps_message_and_code_for_declared_exceptions():
    from tts_quality import generate_with_quality_retry

    class Declared(RuntimeError):
        error_code = "tts_upstream_timeout"

    with pytest.raises(TtsQualityError) as ctx:
        generate_with_quality_retry(
            lambda: (_ for _ in ()).throw(Declared("timeout")),
            lambda audio: {"passed": True, "diag": "ok"},
            max_retries=1,
        )

    assert ctx.value.error_code == "tts_upstream_timeout"
    assert "连续 1 次失败" in str(ctx.value)


def test_assess_wav_file_short_audio_bypass(tmp_path):
    path = tmp_path / "short.wav"
    path.write_bytes(_wav_of_seconds(2.0))

    result = assess_wav_file(str(path), "啊" * 4)

    assert result["passed"] is True
    assert result["reason"] == "normal"
    assert "短文本" in result["diag"]


def test_strip_quality_ceiling_keeps_original_bytes_when_field_absent():
    raw = b'{"input": "hi", "spaces": 1}'
    parsed = strip_quality_ceiling(raw)
    assert parsed.upstream_raw_body is raw
    assert parsed.ceiling_sec is None


def test_pipeline_keeps_wav_for_debug_when_quality_never_passes(tmp_path):
    backend = _Backend(_wav_of_seconds(0.5))
    backend.max_attempts = 2
    events = []
    pipeline, store = _make_pipeline(
        tmp_path,
        backend,
        assess=lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "拉伸",
            "reason": "stretch",
        },
        events=events,
    )

    with pytest.raises(TtsQualityError) as ctx:
        pipeline.execute("t-qfail", b'{"input": "hi"}')

    assert ctx.value.error_code == "tts_audio_quality_stretch"
    assert (tmp_path / "t-qfail.wav").exists()
    assert (tmp_path / "t-qfail.txt").exists()
    assert not (tmp_path / "t-qfail.opus").exists()
    assert store.wavs and len(store.wavs) == 2


def test_pipeline_keeps_wav_when_opus_encoding_fails(tmp_path):
    backend = _Backend(_wav_of_seconds(0.5))
    events = []
    pipeline, store = _make_pipeline(
        tmp_path,
        backend,
        events=events,
        encode=lambda wav, opus: (_ for _ in ()).throw(RuntimeError("ffmpeg failed")),
    )

    with pytest.raises(RuntimeError, match="ffmpeg failed"):
        pipeline.execute("t-efail", b'{"input": "hi"}')

    assert (tmp_path / "t-efail.wav").exists()
    assert (tmp_path / "t-efail.txt").exists()
    assert store.wavs
    assert "task_done" not in [name for name, _ in events]


def test_pipeline_keeps_wav_when_encoded_opus_artifact_is_missing(tmp_path):
    backend = _Backend(_wav_of_seconds(0.5))
    pipeline, _ = _make_pipeline(
        tmp_path,
        backend,
        encode=lambda wav, opus: None,
    )

    with pytest.raises(FileNotFoundError):
        pipeline.execute("t-no-opus", b'{"input": "hi"}')

    assert (tmp_path / "t-no-opus.wav").exists()
    assert (tmp_path / "t-no-opus.txt").exists()


def test_pipeline_succeeds_even_if_intermediate_wav_removal_fails(tmp_path):
    backend = _Backend(_wav_of_seconds(0.5))
    events = []
    pipeline, store = _make_pipeline(tmp_path, backend, events=events)

    def broken_delete(task_id):
        raise OSError("busy")

    store.delete_wav = broken_delete

    result = pipeline.execute("t-del-fail", b'{"input": "hi"}')

    assert result == "/download/t-del-fail.opus"
    assert (tmp_path / "t-del-fail.wav").exists()
    assert (tmp_path / "t-del-fail.opus").exists()
    warnings = [payload for name, payload in events if name == "wav_delete_failed"]
    assert warnings == [{"task_id": "t-del-fail", "error": "busy"}]


def test_pipeline_keeps_wav_and_warns_when_encoded_opus_is_zero_bytes(tmp_path):
    backend = _Backend(_wav_of_seconds(0.5))
    events = []
    pipeline, store = _make_pipeline(
        tmp_path,
        backend,
        events=events,
        encode=lambda wav, opus: open(opus, "wb").write(b""),
    )
    deleted = []
    original_delete = store.delete_wav

    def recording_delete(task_id):
        deleted.append(task_id)
        return original_delete(task_id)

    store.delete_wav = recording_delete

    result = pipeline.execute("t-empty-opus", b'{"input": "hi"}')

    assert result == "/download/t-empty-opus.opus"
    assert (tmp_path / "t-empty-opus.wav").exists()
    assert (tmp_path / "t-empty-opus.opus").stat().st_size == 0
    assert deleted == []
    warnings = [payload for name, payload in events if name == "opus_empty_keep_wav"]
    assert warnings == [{"task_id": "t-empty-opus", "opus_bytes": 0}]
