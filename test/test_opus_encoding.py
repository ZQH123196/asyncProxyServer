"""Opus 编码并发上限与 compression_level 参数测试。"""

import subprocess
from pathlib import Path


def test_encode_opus_passes_configured_compression_level(isolated_main, monkeypatch, tmp_path):
    captured_cmds: list[list[str]] = []
    wav_path = str(tmp_path / "in.wav")
    opus_path = str(tmp_path / "out.opus")
    Path(wav_path).write_bytes(b"RIFF")

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        Path(opus_path).write_bytes(b"OggS")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(isolated_main.subprocess, "run", fake_run)

    assert isolated_main.OPUS_COMPRESSION_LEVEL == 5
    assert isolated_main.ENCODE_CONCURRENCY == isolated_main.SERVER_ENV.encode_concurrency
    assert isolated_main._encode_semaphore._value == isolated_main.ENCODE_CONCURRENCY

    isolated_main._encode_opus(wav_path, opus_path)

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    idx = cmd.index("-compression_level")
    assert cmd[idx + 1] == "5"
