"""P-B4 回归：WS submit 与 HTTP 统一归一化 task_id，写盘路径不越出 AUDIO_DIR。"""

import asyncio
import json
from pathlib import Path

import pytest

import main as main_module
from artifact_store import normalize_submit_task_id


class _FakeRequest:
    def __init__(self, body: bytes):
        self._body = body

    async def body(self):
        return self._body


class _RecordingBackend:
    name = "fake"
    max_attempts = 1

    def generate(self, raw_body):
        return b"fake-wav-bytes"

    def close(self):
        pass


def _patch_tts_artifacts(runtime, monkeypatch):
    encoded = []

    def fake_encode(wav_path, opus_path):
        root = Path(runtime.artifact_store.audio_dir).resolve()
        assert Path(wav_path).resolve().parent == root
        assert Path(opus_path).resolve().parent == root
        Path(opus_path).write_bytes(b"OggS-fake")
        encoded.append(opus_path)

    monkeypatch.setattr(runtime.tts_pipeline, "_encode", fake_encode)
    monkeypatch.setattr(runtime.tts_pipeline, "_backend", _RecordingBackend())
    monkeypatch.setattr(
        runtime.tts_pipeline,
        "_assess_wav",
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
def test_sanitize_task_id_existing_behavior_preserved(raw, expected):
    assert normalize_submit_task_id(raw) == expected


def test_ws_submit_normalizes_task_ids_and_http_ws_use_same_key(
    isolated_runtime, monkeypatch
):
    runtime = isolated_runtime.runtime
    app = isolated_runtime.app
    _patch_tts_artifacts(runtime, monkeypatch)
    audio_dir = Path(runtime.artifact_store.audio_dir).resolve()
    outside_dir = audio_dir.parent
    cases = {"../escape": "escape", "../x.wav": "x", "a/b": "b"}
    body = json.dumps({"input": "你好"}).encode()

    async def scenario():
        for raw, expected in cases.items():
            ws_response = await runtime.ws_operations["submit"](
                "req-ws",
                {"task_id": raw},
                body,
            )
            assert ws_response["text"]["task_id"] == expected
            ws_record = await asyncio.wait_for(
                runtime.executor.wait(expected), timeout=5
            )
            assert ws_record.status == "success"

            http_response = await app.state.proxy_start_tts(_FakeRequest(body), raw)
            assert http_response == {"task_id": expected, "status": "pending"}
            http_record = await asyncio.wait_for(
                runtime.executor.wait(expected), timeout=5
            )
            assert http_record.status == "success"

        await runtime.executor.drain()

    asyncio.run(scenario())

    for raw, expected in cases.items():
        for extension in (".txt", ".opus"):
            assert (audio_dir / f"{expected}{extension}").is_file()
        assert not (audio_dir / f"{expected}.wav").exists()
        assert not (outside_dir / f"{expected}.txt").exists()
        assert not (outside_dir / f"{expected}.wav").exists()
        assert not (outside_dir / f"{expected}.opus").exists()
        assert runtime.query_task(expected)["status"] == "success"
        assert runtime.query_task(raw)["result"] == main_module.TASK_NOT_FOUND_RESULT


def test_run_tts_task_rejects_task_id_escaping_audio_dir(isolated_runtime):
    runtime = isolated_runtime.runtime
    outside_parent = Path(runtime.artifact_store.audio_dir).resolve().parent

    for raw in ("../report2-escape", "a/report2-escape"):
        with pytest.raises(ValueError, match="AUDIO_DIR"):
            runtime.tts_pipeline.execute(raw, b'{"input": "\xe4\xbd\xa0\xe5\xa5\xbd"}')

    assert not (outside_parent / "report2-escape.txt").exists()
    assert not (outside_parent / "report2-escape.wav").exists()
    assert not (outside_parent / "report2-escape.opus").exists()
