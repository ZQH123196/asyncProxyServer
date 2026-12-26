"""Item 167 P3 离线回归：真实失败/误判样本、数字读音计量与上限分类。"""

import re

import pytest

from tts_quality import assess_tts_audio_duration

_HAN_RE = re.compile(r'[\u4e00-\u9fff]')
_DIGIT_RE = re.compile(r'\d')

# 335 章 seg0_2 normalize 后样本：72 汉字 + 57 数字。
NORM_335_SEG2 = (
    "属性，力量十七变成十八，体质十六变成十七，敏捷 16，智力12，感知13，魅力17 "
    "技能，单手武器167，双手武器102，长杆武器170，盾防57，弓箭35，弩箭40，"
    "投掷145，潜行20，乘骑125，跑动103，侦查45，战术135，社交85，统御104，"
    "训练115，交易48，管理105，医术 243，驯兽95 "
)

# 164 章 seg0_8 normalize 后样本：69 汉字 + 44 数字。
NORM_164_SEG8 = (
    "莉亚维沙恩杜洛希尔 等级，1级二百分之零 "
    "属性，力量10，体质11，敏捷13，智力17，感知12，魅力15 "
    "技能，单手武器50，双手武器28，长杆武器35，弓箭52，弩箭34，投掷101，"
    "乘骑43，跑动45，侦查32，战术31，社交21，交易43，管理75，医术67，工程60 "
)

# 312 章 seg0_1 normalize 后样本：56 汉字 + 47 数字。
NORM_312_SEG1 = (
    "等级，1级二百分之零 "
    "属性，力量13，体质12，敏捷16，智力14，感知13，魅力13 "
    "技能，单手武器100，双手武器 67，弓箭 53，弩箭 89，潜行120，侦查100，"
    "盗窃100，跑动 110，投掷100，乘骑 92，训练 50，统御 35，医术 57，驯兽 34 "
)

# 185 章 seg0_6 normalize 后样本：105 汉字。
NORM_185_SEG6 = (
    "房间内，被几个强壮牧师死死按住，被用神圣钝锥猛转脑门的凯伦爵士大声哀嚎着，"
    "惨叫着求饶： “哼啊啊啊！我错了！我错了！我是被蛊惑了！不爱了！我再也不爱！"
    "啊啊啊啊！，” 强壮牧师看向手中的谎言侦测圣印红光闪烁，顿时冷笑道："
    "“竟然还在撒谎！该罚！” “哼啊啊啊啊啊，” "
)

# 262 章 seg0_9 normalize 后样本：201 汉字。
NORM_262_SEG9 = (
    "“不！我要杀了你们！，为什么！，我只是想活下去！我，我不想死，” "
    "肥鼠王双目通红，肥肉颤抖，皮肤下一阵蠕动，仿佛有某种可怕的东西要破体而出！ "
    "轰隆隆—— 此时，沃尔正带着冲锋投掷完投枪的凶暴龙血重骑兵们在山坡下调转马头，"
    "准备再来一次盲掷，继续消耗鼠人的数量。 即使看不见恶臭云雾内的鼠人，"
    "以它们的密集程度，有着冲锋加成的投枪基本上也不会落空。 "
    "“兄弟们！随我冲锋！” 沃尔声音激昂，高举着从萝卜身侧的武器袋中抽出的"
    "一根撕裂者投枪，身后勒马转向的龙血重骑们也热血沸腾，高喊道： “杀！” "
)


def _counts(text: str) -> tuple[int, int]:
    return len(_HAN_RE.findall(text)), len(_DIGIT_RE.findall(text))


def test_fixture_shapes_match_p3_report():
    assert _counts(NORM_335_SEG2) == (72, 57)
    assert _counts(NORM_164_SEG8) == (69, 44)
    assert _counts(NORM_312_SEG1) == (56, 47)
    assert _counts(NORM_185_SEG6) == (105, 0)
    assert _counts(NORM_262_SEG9) == (201, 0)


def test_seg_335_natural_audio_passes_even_with_ceiling():
    for duration in (43.76, 51.92, 55.20, 68.80):
        result = assess_tts_audio_duration(duration, NORM_335_SEG2)
        assert result["passed"] is True, result
        assert result["reason"] == "normal"

    for duration in (51.92, 55.20, 68.80):
        result = assess_tts_audio_duration(
            duration, NORM_335_SEG2, ceiling_sec=77.44
        )
        assert result["passed"] is True, result
        assert result["reason"] == "normal"


def test_seg_164_natural_audio_passes_even_with_ceiling():
    for duration in (34.96, 43.04, 57.84):
        result = assess_tts_audio_duration(duration, NORM_164_SEG8)
        assert result["passed"] is True, result
        assert result["reason"] == "normal"

    for duration in (34.96, 43.04):
        result = assess_tts_audio_duration(
            duration, NORM_164_SEG8, ceiling_sec=68.80
        )
        assert result["passed"] is True, result
        assert result["reason"] == "normal"


def test_seg_312_natural_audio_passes():
    for duration in (26.64, 38.56):
        result = assess_tts_audio_duration(duration, NORM_312_SEG1)
        assert result["passed"] is True, result
        assert result["reason"] == "normal"

    for duration in (26.64, 38.56):
        result = assess_tts_audio_duration(
            duration, NORM_312_SEG1, ceiling_sec=68.80
        )
        assert result["passed"] is True, result
        assert result["reason"] == "normal"


def test_seg_185_ceiling_reached_is_not_reported_as_stretch():
    result = assess_tts_audio_duration(
        60.08, NORM_185_SEG6, ceiling_sec=60.08
    )
    assert result["passed"] is False
    assert result["reason"] == "ceiling_reached"
    assert "达到上限" in result["diag"]
    assert "未自然收尾" in result["diag"]
    assert "拉伸" not in result["diag"]
    assert "60.08" in result["diag"]
    assert "60.08s" in result["diag"]

    # 无 ceiling 时仍按旧每字阈值判断；30s 自然音频正常通过。
    without_ceiling = assess_tts_audio_duration(60.08, NORM_185_SEG6)
    assert without_ceiling["passed"] is False
    assert without_ceiling["reason"] == "stretch"

    natural = assess_tts_audio_duration(30.0, NORM_185_SEG6)
    assert natural["passed"] is True
    assert natural["reason"] == "normal"


def test_seg_262_ceiling_reached_is_not_reported_as_stretch():
    result = assess_tts_audio_duration(
        104.00, NORM_262_SEG9, ceiling_sec=104.00
    )
    assert result["passed"] is False
    assert result["reason"] == "ceiling_reached"
    assert "达到上限" in result["diag"]
    assert "未自然收尾" in result["diag"]
    assert "拉伸" not in result["diag"]
    assert "104.00" in result["diag"]

    natural = assess_tts_audio_duration(30.0, NORM_262_SEG9)
    assert natural["passed"] is True
    assert natural["reason"] == "normal"


def test_mixed_numbers_are_counted_in_duration_check():
    text = "力量167，敏捷120"
    # 4 汉字 + 167(一百六十七=5) + 120(一百二十=4) = 13 字。
    result = assess_tts_audio_duration(6.0, text)
    assert result["passed"] is True
    assert result["reason"] == "normal"

    stretched = assess_tts_audio_duration(10.0, text)
    assert stretched["passed"] is False
    assert stretched["reason"] == "stretch"
    assert "字数=13" in stretched["diag"]


@pytest.mark.parametrize("text", ["167", "000", "3.14"])
def test_digit_only_text_has_pronounceable_units(text):
    crushed = assess_tts_audio_duration(0.05, text)
    assert crushed["passed"] is False
    assert crushed["reason"] == "crush"
    assert "无有效" not in crushed["diag"]

    natural = assess_tts_audio_duration(1.0, text)
    assert natural["passed"] is True
    assert natural["reason"] == "normal"


def test_latin_word_branch_counts_numbers_without_changing_thresholds():
    assert assess_tts_audio_duration(2.0, "chapter 167")["reason"] == "normal"
    assert assess_tts_audio_duration(0.05, "chapter 167")["reason"] == "crush"
    stretched = assess_tts_audio_duration(10.0, "chapter 167")
    assert stretched["reason"] == "stretch"
    assert "词数=5" in stretched["diag"]


def test_japanese_and_korean_thresholds_unchanged():
    assert assess_tts_audio_duration(2.0, "こんにちは")["reason"] == "normal"
    assert assess_tts_audio_duration(0.05, "안녕하세요")["reason"] == "crush"


def test_real_stretch_and_crush_still_fail_with_ceiling_far_away():
    text = "啊" * 100
    stretched = assess_tts_audio_duration(100.0, text, ceiling_sec=110.0)
    assert stretched["passed"] is False
    assert stretched["reason"] == "stretch"
    assert "拉伸" in stretched["diag"]

    crushed = assess_tts_audio_duration(1.0, text, ceiling_sec=100.0)
    assert crushed["passed"] is False
    assert crushed["reason"] == "crush"
    assert "挤碎" in crushed["diag"]


def test_ceiling_boundary_is_95_percent_and_invalid_ceiling_is_ignored():
    text = "啊" * 100
    assert assess_tts_audio_duration(94.99, text, ceiling_sec=100.0)["reason"] == "stretch"
    assert (
        assess_tts_audio_duration(95.0, text, ceiling_sec=100.0)["reason"]
        == "ceiling_reached"
    )

    for invalid in (0, -1, float("nan"), float("inf"), "60", True, None):
        result = assess_tts_audio_duration(30.0, NORM_185_SEG6, ceiling_sec=invalid)
        assert result["passed"] is True, (invalid, result)


def test_punctuation_only_text_is_still_invalid():
    result = assess_tts_audio_duration(2.0, "，。！？ ")
    assert result["passed"] is False
    assert result["reason"] == "invalid_content"
