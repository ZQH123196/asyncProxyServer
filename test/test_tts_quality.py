import pytest

from executor import failure_code_of
from tts_quality import (
    TtsQualityError,
    assess_tts_audio_duration,
    assess_wav_file,
    generate_with_quality_retry,
)


@pytest.mark.parametrize(
    ("duration_sec", "expected_passed", "expected_label"),
    [
        (1.0, False, "挤碎"),
        (22.2, True, "正常"),
        (100.0, False, "拉伸"),
    ],
)
def test_assess_chinese_tts_duration(duration_sec, expected_passed, expected_label):
    result = assess_tts_audio_duration(duration_sec, "啊" * 100)

    assert result["passed"] is expected_passed
    assert expected_label in result["diag"]


def test_regenerates_after_bad_audio_or_validation_error():
    attempts = iter(["quality_failure", "invalid_wav", "valid"])

    def generate_audio():
        return next(attempts).encode()

    def validate_audio(audio):
        if audio == b"quality_failure":
            return {"passed": False, "diag": "挤碎"}
        if audio == b"invalid_wav":
            raise ValueError("not a wav")
        return {"passed": True, "diag": "正常"}

    audio, quality, attempt = generate_with_quality_retry(
        generate_audio,
        validate_audio,
        max_retries=3,
    )

    assert audio == b"valid"
    assert quality["passed"] is True
    assert attempt == 3


def test_retries_exhaustion_raises_after_three_bad_audio_results():
    def generate_audio():
        return b"bad"

    def validate_audio(_audio):
        return {"passed": False, "diag": "拉伸"}

    with pytest.raises(RuntimeError, match="连续 3 次不合格"):
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=3)


def test_assess_english_tts_duration_uses_word_thresholds():
    result = assess_tts_audio_duration(0.1, "hello world")

    assert result["passed"] is False
    assert "挤碎" in result["diag"]


@pytest.mark.parametrize(
    ("duration_sec", "char_count"),
    [
        (8.133, 31),  # ZONOS3-Mini 实测（本机 CPU，参考音克隆）每字 262ms
        (5.2, 13),    # Ming-3.0-tts-0.5B 实测（Win_AI_Server NPU）每字 400ms
    ],
)
def test_local_tts_normal_output_passes_quality_gate(duration_sec, char_count):
    result = assess_tts_audio_duration(duration_sec, "字" * char_count)

    assert result["passed"] is True
    assert "正常" in result["diag"]


def test_retry_exhaustion_preserves_backend_error_code():
    class BackendTimeout(RuntimeError):
        error_code = "tts_upstream_timeout"

    def generate_audio():
        raise BackendTimeout("read timed out")

    def validate_audio(_audio):
        return {"passed": True, "diag": "正常"}

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=1)

    assert ctx.value.error_code == "tts_upstream_timeout"


def test_retry_exhaustion_classifies_ceiling_reached_quality_failure():
    def generate_audio():
        return b"audio"

    def validate_audio(_audio):
        return {
            "passed": False,
            "diag": "达到上限/未自然收尾 | 时长=60.08s 达到或超过上限的95%（上限=60.08s）",
            "reason": "ceiling_reached",
        }

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=2)

    assert "连续 2 次不合格" in str(ctx.value)
    assert "达到上限" in str(ctx.value)
    assert ctx.value.error_code == "tts_audio_quality_ceiling_reached"


def test_retry_exhaustion_classifies_stretch_quality_failure():
    def generate_audio():
        return b"audio"

    def validate_audio(_audio):
        return {"passed": False, "diag": "拉伸", "reason": "stretch"}

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=1)

    assert ctx.value.error_code == "tts_audio_quality_stretch"


def test_retry_exhaustion_classifies_crush_quality_failure():
    def generate_audio():
        return b"audio"

    def validate_audio(_audio):
        return {"passed": False, "diag": "挤碎", "reason": "crush"}

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=1)

    assert ctx.value.error_code == "tts_audio_quality_crush"


@pytest.mark.parametrize(
    "reason",
    [None, "invalid_content", "empty_audio", "generation", "normal"],
)
def test_retry_exhaustion_unmapped_quality_reason_keeps_runtime_error_code(reason):
    def generate_audio():
        return b"audio"

    def validate_audio(_audio):
        return {"passed": False, "diag": "未映射原因", "reason": reason}

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=1)

    assert not isinstance(ctx.value, TtsQualityError)
    assert failure_code_of(ctx.value) == "RuntimeError"


def test_retry_exhaustion_plain_exception_keeps_runtime_error_code():
    def generate_audio():
        raise ValueError("bad wav")

    def validate_audio(_audio):
        return {"passed": True, "diag": "正常", "reason": "normal"}

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=2)

    assert not isinstance(ctx.value, TtsQualityError)
    assert failure_code_of(ctx.value) == "RuntimeError"


def test_retry_exhaustion_uses_last_quality_reason_for_error_code():
    results = iter([
        {"passed": False, "diag": "拉伸", "reason": "stretch"},
        {"passed": False, "diag": "达到上限", "reason": "ceiling_reached"},
    ])

    def generate_audio():
        return b"audio"

    def validate_audio(_audio):
        return next(results)

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(generate_audio, validate_audio, max_retries=2)

    assert ctx.value.error_code == "tts_audio_quality_ceiling_reached"
    assert "达到上限" in str(ctx.value)


def test_ceiling_reached_cap_is_independent_of_general_max_retries():
    calls = []

    def generate_audio():
        calls.append(1)
        return b"audio"

    def validate_audio(_audio):
        return {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        }

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(
            generate_audio,
            validate_audio,
            max_retries=5,
            ceiling_max_retries=2,
        )

    assert len(calls) == 2
    assert "连续 2 次不合格" in str(ctx.value)
    assert ctx.value.error_code == "tts_audio_quality_ceiling_reached"


def test_ceiling_reached_cap_is_configurable():
    calls = []

    def generate_audio():
        calls.append(1)
        return b"audio"

    def validate_audio(_audio):
        return {
            "passed": False,
            "diag": "达到上限/未自然收尾",
            "reason": "ceiling_reached",
        }

    with pytest.raises(RuntimeError):
        generate_with_quality_retry(
            generate_audio,
            validate_audio,
            max_retries=5,
            ceiling_max_retries=1,
        )

    assert len(calls) == 1


def test_non_retryable_backend_error_fails_fast_without_retry():
    calls = []

    class Rejected(RuntimeError):
        error_code = "tts_upstream_http_client_error"
        retryable = False

    def generate_audio():
        calls.append(1)
        raise Rejected("HTTP 400")

    with pytest.raises(RuntimeError) as ctx:
        generate_with_quality_retry(
            generate_audio,
            lambda _audio: {"passed": True, "diag": "正常"},
            max_retries=3,
        )

    assert len(calls) == 1
    assert ctx.value.error_code == "tts_upstream_http_client_error"


def test_assess_wav_file_returns_measured_duration(tmp_path):
    import io
    import wave

    path = tmp_path / "duration.wav"
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * 16000)
    path.write_bytes(buffer.getvalue())

    result = assess_wav_file(str(path), "你好")

    assert result["passed"] is True
    assert result["duration_sec"] == pytest.approx(1.0, abs=0.01)


def test_zero_duration_is_empty_audio_not_short_bypass():
    result = assess_tts_audio_duration(0.0, "你好")

    assert result["passed"] is False
    assert result["reason"] == "empty_audio"


def test_long_text_crushed_under_three_seconds_fails():
    result = assess_tts_audio_duration(1.0, "啊" * 100)

    assert result["passed"] is False
    assert result["reason"] == "crush"


def test_short_text_short_audio_passes_without_stretch_false_positive():
    # 5 个中文字在 3 秒内属于自然短句，平均时长超过拉伸阈值不应误判。
    result = assess_tts_audio_duration(3.0, "你好世界啊")

    assert result["passed"] is True
    assert result["reason"] == "normal"


def test_short_text_still_fails_when_ceiling_is_touched():
    result = assess_tts_audio_duration(2.0, "你好世界", ceiling_sec=1.0)

    assert result["passed"] is False
    assert result["reason"] == "ceiling_reached"
