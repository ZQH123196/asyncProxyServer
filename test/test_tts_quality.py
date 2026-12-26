import pytest

from tts_quality import assess_tts_audio_duration, generate_with_quality_retry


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
