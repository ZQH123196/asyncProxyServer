from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass


QualityResult = dict[str, object]
FailureCallback = Callable[[int, QualityResult | None, Exception | None], None]

_CJK_SYLLABIC_RE = re.compile(
    r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff'
    r'\u3040-\u309f\u30a0-\u30ff'
    r'\uac00-\ud7af\u3130-\u318f]'
)
_ALPHA_RE = re.compile(r'[^\W\d_]', re.UNICODE)
_WORD_RE = re.compile(r"[^\W\d_]+(?:[-'][^\W\d_]+)*", re.UNICODE)
_NUMBER_RE = re.compile(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?')

_CN_DIGITS = "零一二三四五六七八九"
_CN_UNITS4 = ("", "十", "百", "千")

_QUALITY_ERROR_CODES = {
    "ceiling_reached": "tts_audio_quality_ceiling_reached",
    "stretch": "tts_audio_quality_stretch",
    "crush": "tts_audio_quality_crush",
}

DEFAULT_CEILING_MAX_ATTEMPTS = 2
"""ceiling_reached 独立总尝试上限默认值（含首次）：触顶多为硬截断，盲目重跑烧 GPU。"""


class TtsQualityError(RuntimeError):
    """连续重试耗尽后的质检失败。error_code 是可选稳定分类。

    无稳定分类时不构造本类，而回落到普通 `RuntimeError`（对外 error_code
    仍为 `RuntimeError`），保持既有失败分类语义不变。
    """

    def __init__(self, message: str, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code: str | None = error_code


def _retry_exhausted_error(message: str, error_code: str | None) -> RuntimeError:
    """构造重试耗尽异常：有稳定分类用专用类，否则保持普通 RuntimeError。"""
    if error_code:
        return TtsQualityError(message, error_code=error_code)
    return RuntimeError(message)


@dataclass(frozen=True)
class TtsRequest:
    """从原始请求体解析出的 TTS 管线输入。"""

    input_text: str
    ceiling_sec: float | None
    upstream_raw_body: bytes


def coerce_ceiling_sec(value: object) -> float | None:
    """只接受有限正数作为时长上限；其余输入按未提供处理。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ceiling = float(value)
    if not math.isfinite(ceiling) or ceiling <= 0:
        return None
    return ceiling


def _chinese_int_syllables(number_digits: str) -> int:
    """估计一个阿拉伯整数按中文口语读出的音节数。"""
    stripped = number_digits.lstrip("0")
    if not stripped:
        return len(number_digits)
    # 前导零的长编号按逐位读；超长数字串同样逐位读，避免构造巨大数词。
    if len(stripped) != len(number_digits) or len(stripped) > 9:
        return len(number_digits)

    groups: list[str] = []
    remaining = stripped
    while remaining:
        groups.append(remaining[-4:])
        remaining = remaining[:-4]

    syllables = 0
    written = False
    need_zero = False
    for group_index in range(len(groups) - 1, -1, -1):
        group = groups[group_index]
        if int(group) == 0:
            if written:
                need_zero = True
            continue
        if written and (need_zero or len(group) < 4 or group[0] == "0"):
            syllables += 1  # 零
        need_zero = False

        section: list[str] = []
        pending_zero = False
        for index, char in enumerate(group):
            digit = int(char)
            place = len(group) - 1 - index
            if digit == 0:
                if section:
                    pending_zero = True
                continue
            if pending_zero:
                section.append("零")
                pending_zero = False
            if place == 1 and digit == 1 and not written and not section:
                section.append("十")
            else:
                section.append(_CN_DIGITS[digit] + _CN_UNITS4[place])
        syllables += sum(len(part) for part in section)
        written = True
        if group_index > 0:
            syllables += 1  # 万 / 亿
    return syllables


def _english_under100_units(number: int) -> int:
    if number < 20:
        return 1
    return 1 if number % 10 == 0 else 2


def _english_int_units(number_digits: str) -> int:
    """估计阿拉伯整数按英文口语读出的词数。"""
    stripped = number_digits.lstrip("0")
    if not stripped:
        return len(number_digits)
    if len(stripped) != len(number_digits) or len(stripped) > 9:
        return len(number_digits)
    number = int(stripped)
    if number < 100:
        return _english_under100_units(number)
    if number < 1000:
        remainder = number % 100
        return 2 if remainder == 0 else 2 + _english_under100_units(remainder)
    if number < 1_000_000:
        words = _english_int_units(str(number // 1000)) + 1  # thousand
        remainder = number % 1000
        return words if remainder == 0 else words + _english_int_units(str(remainder))
    words = _english_int_units(str(number // 1_000_000)) + 1  # million
    remainder = number % 1_000_000
    return words if remainder == 0 else words + _english_int_units(str(remainder))


def _numeric_units(text: str, *, cjk_style: bool) -> int:
    total = 0
    for match in _NUMBER_RE.finditer(text):
        token = match.group().replace(",", "")
        if "." in token:
            integer_part, fraction_part = token.split(".", 1)
            total += 1  # 点 / point
            total += len(fraction_part)
            total += (
                _chinese_int_syllables(integer_part)
                if cjk_style
                else _english_int_units(integer_part)
            )
        else:
            total += (
                _chinese_int_syllables(token)
                if cjk_style
                else _english_int_units(token)
            )
    return total


def assess_tts_audio_duration(
    duration_sec: float,
    text: str,
    ceiling_sec: float | None = None,
) -> QualityResult:
    """Check whether average TTS duration per written unit is plausible."""
    syllabic_chars = len(_CJK_SYLLABIC_RE.findall(text))
    alpha_chars = len(_ALPHA_RE.findall(text)) - syllabic_chars
    has_numbers = _NUMBER_RE.search(text) is not None

    if syllabic_chars + alpha_chars == 0 and not has_numbers:
        return {"passed": False, "diag": "原文无有效字符，无法校验", "reason": "invalid_content"}

    if syllabic_chars + alpha_chars == 0:
        # 纯数字文本按字/音节计，不能因只统计字母而落到 unit_count=0。
        cjk_branch = True
    else:
        cjk_branch = syllabic_chars > alpha_chars * 0.3

    if cjk_branch:
        unit_count = syllabic_chars + alpha_chars + _numeric_units(text, cjk_style=True)
        unit_name = "字"
        crush_ms = 20
        stretch_ms = 500
    else:
        unit_count = len(_WORD_RE.findall(text)) + _numeric_units(text, cjk_style=False)
        unit_name = "词"
        crush_ms = 80
        stretch_ms = 1500

    if unit_count == 0:
        return {"passed": False, "diag": "原文无有效单元，无法校验", "reason": "invalid_unit"}

    if duration_sec <= 0:
        return {"passed": False, "diag": "音频时长为 0（空音频）", "reason": "empty_audio"}

    ceiling = coerce_ceiling_sec(ceiling_sec)
    if ceiling is not None and duration_sec >= ceiling * 0.95:
        return {
            "passed": False,
            "diag": f"达到上限/未自然收尾 | 时长={duration_sec:.2f}s 达到或超过上限的95%（上限={ceiling:.2f}s）",
            "reason": "ceiling_reached",
        }

    ms_per_unit = (duration_sec / unit_count) * 1000

    if ms_per_unit < crush_ms:
        return {
            "passed": False,
            "diag": f"挤碎 | 每{unit_name}={ms_per_unit:.1f}ms < {crush_ms}ms | {unit_name}数={unit_count} 时长={duration_sec:.2f}s",
            "reason": "crush",
        }

    # 极短文本（中文有效单元 ≤10 字或英文 ≤4 词）在 0 < 时长 ≤3s 时，
    # 自然尾部静音或起音会让每个单元的平均时长虚高，免于拉伸误判。
    # 空音频、触顶上限与挤碎已在前面的规则里裁决，这里不重复放行。
    short_text_limit = 10 if cjk_branch else 4
    short_audio_limit_sec = 3.0
    if unit_count <= short_text_limit and 0 < duration_sec <= short_audio_limit_sec:
        return {
            "passed": True,
            "diag": f"正常 | 短文本≤{short_text_limit}{unit_name}且音频≤{short_audio_limit_sec:g}s免于拉伸误判 | 每{unit_name}={ms_per_unit:.1f}ms | {unit_name}数={unit_count} 时长={duration_sec:.2f}s",
            "reason": "normal",
        }

    if ms_per_unit > stretch_ms:
        return {
            "passed": False,
            "diag": f"拉伸 | 每{unit_name}={ms_per_unit:.1f}ms > {stretch_ms}ms | {unit_name}数={unit_count} 时长={duration_sec:.2f}s",
            "reason": "stretch",
        }

    return {
        "passed": True,
        "diag": f"正常 | 每{unit_name}={ms_per_unit:.1f}ms | {unit_name}数={unit_count} 时长={duration_sec:.2f}s",
        "reason": "normal",
    }


def strip_quality_ceiling(raw_body: bytes) -> TtsRequest:
    """解析请求体并剥离仅供本服务质检使用的 `quality_ceiling_sec`。

    未带该字段时保持原始请求字节原样透传；带该字段时以
    `json.dumps(..., ensure_ascii=False).encode("utf-8")` 重建不含它的请求体。
    """
    body_json = json.loads(raw_body)
    input_text = body_json.get("input", "")
    ceiling_sec = coerce_ceiling_sec(body_json.get("quality_ceiling_sec"))
    if "quality_ceiling_sec" not in body_json:
        return TtsRequest(
            input_text=input_text,
            ceiling_sec=ceiling_sec,
            upstream_raw_body=raw_body,
        )
    stripped = {
        key: value
        for key, value in body_json.items()
        if key != "quality_ceiling_sec"
    }
    return TtsRequest(
        input_text=input_text,
        ceiling_sec=ceiling_sec,
        upstream_raw_body=json.dumps(stripped, ensure_ascii=False).encode("utf-8"),
    )


def assess_wav_file(
    wav_path: str,
    text: str,
    ceiling_sec: float | None = None,
) -> QualityResult:
    """读取 WAV 时长并交给 `assess_tts_audio_duration` 统一裁决。

    这里不做任何按时长前置放行：空音频、触顶上限、挤碎与拉伸都按同一套规则判断。
    """
    import soundfile as sf

    duration = sf.info(wav_path).duration
    result = assess_tts_audio_duration(duration, text, ceiling_sec=ceiling_sec)
    return {**result, "duration_sec": duration}


def _quality_failure_code(quality: QualityResult) -> str | None:
    reason = quality.get("reason")
    if isinstance(reason, str):
        return _QUALITY_ERROR_CODES.get(reason)
    return None


def generate_with_quality_retry(
    generate_audio: Callable[[], bytes],
    validate_audio: Callable[[bytes], QualityResult],
    max_retries: int,
    on_failure: FailureCallback | None = None,
    ceiling_max_retries: int = DEFAULT_CEILING_MAX_ATTEMPTS,
) -> tuple[bytes, QualityResult, int]:
    """Regenerate when quality validation fails or cannot parse the audio.

    适配层声明 `retryable=False` 的确定性错误立即失败；`ceiling_reached` 独立受
    `ceiling_max_retries` 限制（含首次），不耗尽通用重试次数空烧 GPU。
    """
    if max_retries < 1:
        raise ValueError("max_retries must be at least 1")
    if ceiling_max_retries < 1:
        raise ValueError("ceiling_max_retries must be at least 1")

    ceiling_failures = 0
    for attempt in range(1, max_retries + 1):
        try:
            audio = generate_audio()
            quality = validate_audio(audio)
        except Exception as exc:
            if on_failure:
                on_failure(attempt, None, exc)
            retryable = getattr(exc, "retryable", True) is not False
            if not retryable or attempt == max_retries:
                # 保留适配层声明的稳定分类，供执行器写进任务表 error_code。
                declared_code = getattr(exc, "error_code", None)
                error_code = declared_code if isinstance(declared_code, str) and declared_code else None
                failure = _retry_exhausted_error(
                    f"TTS 音频生成或质量校验连续 {attempt} 次失败: {exc}",
                    error_code,
                )
                raise failure from exc
            continue

        if quality.get("passed") is True:
            return audio, quality, attempt

        if on_failure:
            on_failure(attempt, quality, None)
        if quality.get("reason") == "ceiling_reached":
            ceiling_failures += 1
            if ceiling_failures >= ceiling_max_retries:
                diag = quality.get("diag", "未知质量问题")
                raise _retry_exhausted_error(
                    f"TTS 音频质量校验连续 {ceiling_failures} 次不合格 | {diag}",
                    _quality_failure_code(quality),
                )
        if attempt == max_retries:
            diag = quality.get("diag", "未知质量问题")
            raise _retry_exhausted_error(
                f"TTS 音频质量校验连续 {attempt} 次不合格 | {diag}",
                _quality_failure_code(quality),
            )
