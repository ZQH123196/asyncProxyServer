"""Opus 编码并发上限与 compression_level 参数测试。"""

import subprocess
from pathlib import Path

from tts_pipeline import OPUS_SAMPLE_RATE, encode_opus


def test_encode_opus_passes_configured_compression_level(monkeypatch, tmp_path):
    captured_cmds: list[list[str]] = []
    wav_path = str(tmp_path / "in.wav")
    opus_path = str(tmp_path / "out.opus")
    Path(wav_path).write_bytes(b"RIFF")

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        Path(opus_path).write_bytes(b"OggS")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("tts_pipeline.subprocess.run", fake_run)

    encode_opus(wav_path, opus_path, compression_level=5)

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    idx = cmd.index("-compression_level")
    assert cmd[idx + 1] == "5"
    assert cmd[cmd.index("-ar") + 1] == str(OPUS_SAMPLE_RATE)
    assert cmd[cmd.index("-c:a") + 1] == "libopus"
    assert cmd[cmd.index("-b:a") + 1] == "96k"
    assert cmd[cmd.index("-application") + 1] == "audio"
    assert cmd[cmd.index("-vbr") + 1] == "on"
    assert cmd[-1] == opus_path


def test_runtime_pipeline_uses_configured_encode_concurrency(isolated_runtime):
    runtime = isolated_runtime.runtime
    assert runtime.tts_pipeline.backend_name == "sglang"
    assert isolated_runtime.env.opus_compression_level == 5
    assert runtime.tts_pipeline._encode_semaphore._value == isolated_runtime.env.encode_concurrency


def test_runtime_pipeline_passes_configured_compression_level_to_ffmpeg(
    isolated_runtime, monkeypatch
):
    runtime = isolated_runtime.runtime
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"OggS")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("tts_pipeline.subprocess.run", fake_run)
    monkeypatch.setattr(runtime.tts_pipeline._backend, "generate", lambda raw_body: b"RIFF")
    monkeypatch.setattr(
        runtime.tts_pipeline,
        "_assess_wav",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": True,
            "diag": "正常",
            "reason": "normal",
        },
    )

    runtime.tts_pipeline.execute("t-compression-level", b'{"input": "hi"}')

    cmd = captured_cmds[0]
    assert cmd[cmd.index("-compression_level") + 1] == str(
        isolated_runtime.env.opus_compression_level
    )
