"""P-B4 回归：WS submit 与 HTTP 统一归一化 task_id，写盘路径不越出 AUDIO_DIR。"""

import asyncio
import json
from pathlib import Path

import pytest


class _FakeRequest:
    def __init__(self, body: bytes):
        self._body = body

    async def body(self):
        return self._body


class _RecordingBackend:
    name = "fake"
    max_attempts = 1

    def generate(self, body_json, raw_body):
        return b"fake-wav-bytes"


def _patch_tts_artifacts(main, monkeypatch):
    encoded = []

    def fake_encode(wav_path, opus_path):
        root = Path(main.AUDIO_DIR).resolve()
        assert Path(wav_path).resolve().parent == root
        assert Path(opus_path).resolve().parent == root
        Path(opus_path).write_bytes(b"OggS-fake")
        encoded.append(opus_path)

    monkeypatch.setattr(main, "_encode_opus", fake_encode)
    monkeypatch.setattr(main, "_TTS_BACKEND", _RecordingBackend())
    monkeypatch.setattr(
        main,
        "_validate_tts_audio_quality",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": True,
            "diag": "正常",
            "reason": "normal",
        },
    )
    return encoded


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../escape", "escape"),
        ("../x.wav", "x"),
        ("a/b", "b"),
        ("a\\b.wav", "b"),
        ("  t-1  ", "t-1"),
        ("", ""),
    ],
)
def test_sanitize_task_id_existing_behavior_preserved(isolated_main, raw, expected):
    assert isolated_main._sanitize_task_id(raw) == expected


def test_ws_submit_normalizes_task_ids_and_http_ws_use_same_key(
    isolated_main, monkeypatch
):
    main = isolated_main
    _patch_tts_artifacts(main, monkeypatch)
    audio_dir = Path(main.AUDIO_DIR).resolve()
    outside_dir = audio_dir.parent
    cases = {"../escape": "escape", "../x.wav": "x", "a/b": "b"}
    body = json.dumps({"input": "你好"}).encode()

    async def scenario():
        for raw, expected in cases.items():
            ws_response = await main.WS_OPERATIONS["submit"](
                "req-ws",
                {"task_id": raw},
                body,
            )
            assert ws_response["text"]["task_id"] == expected
            ws_record = await asyncio.wait_for(
                main._TASKS_EXECUTOR.wait(expected), timeout=5
            )
            assert ws_record.status == "success"

            http_response = await main.proxy_start_tts(_FakeRequest(body), raw)
            assert http_response == {"task_id": expected, "status": "pending"}
            http_record = await asyncio.wait_for(
                main._TASKS_EXECUTOR.wait(expected), timeout=5
            )
            assert http_record.status == "success"

        await main._TASKS_EXECUTOR.drain()

    asyncio.run(scenario())

    for raw, expected in cases.items():
        for extension in (".txt", ".wav", ".opus"):
            assert (audio_dir / f"{expected}{extension}").is_file()
        assert not (outside_dir / f"{expected}.txt").exists()
        assert not (outside_dir / f"{expected}.wav").exists()
        assert not (outside_dir / f"{expected}.opus").exists()
        assert main._query_task(expected)["status"] == "success"
        assert main._query_task(raw)["result"] == main.TASK_NOT_FOUND_RESULT


def test_run_tts_task_rejects_task_id_escaping_audio_dir(isolated_main):
    main = isolated_main
    outside_parent = Path(main.AUDIO_DIR).resolve().parent

    for raw in ("../report2-escape", "a/report2-escape"):
        with pytest.raises(ValueError, match="AUDIO_DIR"):
            main._run_tts_task(raw, b'{"input": "\xe4\xbd\xa0\xe5\xa5\xbd"}')

    assert not (outside_parent / "report2-escape.txt").exists()
    assert not (outside_parent / "report2-escape.wav").exists()
    assert not (outside_parent / "report2-escape.opus").exists()
