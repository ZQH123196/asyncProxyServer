"""产物 HTTP 接口：DELETE 显式删除、/download 仅放行 .opus、固定 TTL 清理。

怕的是：删除接口被路径穿越、/download 把源 wav 或请求 txt 外泄、
固定 TTL 不生效或覆盖磁盘压力策略、以及任务结果 JSON 被顺手扩字段。
"""

import os
import time
from pathlib import Path

import pytest


def _audio_dir(main) -> Path:
    return Path(main.AUDIO_DIR)


def _write_artifact(main, name: str, mtime: float | None = None, content: bytes = b"x") -> Path:
    path = _audio_dir(main) / name
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_routes_are_registered(isolated_main):
    main = isolated_main
    paths = {getattr(route, "path", None) for route in main.app.routes}

    assert "/download/{file_name}" in paths
    assert "/v1/audio/async/artifacts/{task_id}" in paths


def test_delete_removes_all_artifacts_for_the_task_and_keeps_others(isolated_main):
    # Arrange
    main = isolated_main
    opus = _write_artifact(main, "t-del.opus")
    wav = _write_artifact(main, "t-del.wav")
    txt = _write_artifact(main, "t-del.txt")
    other = _write_artifact(main, "t-other.opus")

    # Act
    body = main.delete_artifacts("t-del")

    # Assert
    assert body == {
        "task_id": "t-del",
        "deleted": ["t-del.wav", "t-del.opus", "t-del.txt"],
    }
    assert not opus.exists() and not wav.exists() and not txt.exists()
    assert other.exists()


def test_delete_active_pending_and_running_tasks_returns_409_and_keeps_files(isolated_main):
    main = isolated_main
    pending_file = _write_artifact(main, "t-pending.opus")
    running_file = _write_artifact(main, "t-running.opus")
    main._TASKS.submit("t-pending", b"{}")
    main._TASKS.submit("t-running", b"{}")
    main._TASKS.mark_running("t-running")

    for task_id in ("t-pending", "t-running"):
        with pytest.raises(main.HTTPException) as exc:
            main.delete_artifacts(task_id)
        assert exc.value.status_code == 409

    assert pending_file.exists()
    assert running_file.exists()


def test_delete_missing_artifacts_returns_404_idempotently(isolated_main):
    main = isolated_main

    for _ in range(2):
        with pytest.raises(main.HTTPException) as exc:
            main.delete_artifacts("t-missing")
        assert exc.value.status_code == 404


def test_delete_after_wav_already_removed_is_idempotent(isolated_main):
    main = isolated_main
    opus = _write_artifact(main, "t-clean.opus")
    txt = _write_artifact(main, "t-clean.txt")

    body = main.delete_artifacts("t-clean")

    assert body == {"task_id": "t-clean", "deleted": ["t-clean.opus", "t-clean.txt"]}
    assert not opus.exists() and not txt.exists()
    with pytest.raises(main.HTTPException) as exc:
        main.delete_artifacts("t-clean")
    assert exc.value.status_code == 404


def test_delete_rejects_path_traversal_without_touching_outside_files(isolated_main, tmp_path):
    main = isolated_main
    outside = tmp_path / "outside.opus"
    outside.write_bytes(b"secret")

    for raw in ("../outside", "..", ".", "a/b", "a\\b", "x.wav", f"../{tmp_path.name}/outside"):
        with pytest.raises(main.HTTPException) as exc:
            main.delete_artifacts(raw)
        assert exc.value.status_code == 400
    assert outside.exists()


def test_download_serves_opus_and_rejects_wav_txt_and_traversal(isolated_main):
    main = isolated_main
    opus = _write_artifact(main, "ok.opus", content=b"OggS-opus")
    _write_artifact(main, "source.wav", content=b"RIFF-wav")
    _write_artifact(main, "request.txt", content=b"text")

    response = main.download_artifact("ok.opus")

    assert response.status_code == 200
    assert Path(response.path) == opus
    assert response.media_type == "audio/opus"
    for name in ("source.wav", "request.txt", "missing.opus", "../ok.opus"):
        with pytest.raises(main.HTTPException) as exc:
            main.download_artifact(name)
        assert exc.value.status_code == 404


def test_ws_download_path_only_allows_opus(isolated_main):
    main = isolated_main

    with pytest.raises(ValueError):
        main._artifact_path(Path("/download/source.wav"))
    with pytest.raises(ValueError):
        main._artifact_path(Path("/download/request.txt"))
    assert main._artifact_path(Path("/download/ok.opus")) == _audio_dir(main) / "ok.opus"


def test_fixed_ttl_cleans_old_success_artifacts_even_without_disk_pressure(isolated_main, monkeypatch):
    main = isolated_main
    now = time.time()
    main._TASKS.submit("t-old", b"{}")
    main._TASKS.finish("t-old", "/download/t-old.opus")
    main._TASKS.submit("t-fresh", b"{}")
    main._TASKS.finish("t-fresh", "/download/t-fresh.opus")
    main._TASKS.submit("t-fail", b"{}")
    main._TASKS.fail("t-fail", "boom")
    main._TASKS.submit("t-active", b"{}")

    old = _write_artifact(main, "t-old.opus", mtime=now - 3700)
    old_txt = _write_artifact(main, "t-old.txt", mtime=now - 3700)
    fresh = _write_artifact(main, "t-fresh.opus", mtime=now - 100)
    fresh_txt = _write_artifact(main, "t-fresh.txt", mtime=now - 100)
    failed = _write_artifact(main, "t-fail.txt", mtime=now - 3700)
    active = _write_artifact(main, "t-active.opus", mtime=now - 99999)
    monkeypatch.setattr(main._ARTIFACTS, "_disk_usage", lambda _: (1000, 500, 500))

    main._cleanup_once()

    assert not old.exists()
    assert not old_txt.exists()
    assert fresh.exists()
    assert fresh_txt.exists()
    assert failed.exists()
    assert active.exists()


def test_disk_pressure_retention_still_applies_before_fixed_ttl(isolated_main, monkeypatch):
    main = isolated_main
    now = time.time()
    main._TASKS.submit("t-press", b"{}")
    main._TASKS.finish("t-press", "/download/t-press.opus")
    main._TASKS.submit("t-recent", b"{}")
    main._TASKS.finish("t-recent", "/download/t-recent.opus")

    # 85% 用量下动态保留时间是 1050 秒：1200 秒前过期，500 秒前仍在保留期。
    pressed = _write_artifact(main, "t-press.opus", mtime=now - 1200)
    recent = _write_artifact(main, "t-recent.opus", mtime=now - 500)
    monkeypatch.setattr(main._ARTIFACTS, "_disk_usage", lambda _: (1000, 850, 150))

    main._cleanup_once()

    assert not pressed.exists()
    assert recent.exists()


def test_task_result_json_fields_are_unchanged(isolated_main):
    main = isolated_main
    main._TASKS.submit("t-json", b"{}")
    main._TASKS.finish("t-json", "/download/t-json.opus")

    record = main._query_task("t-json")

    assert record == {
        "task_id": "t-json",
        "status": "success",
        "result": "/download/t-json.opus",
        "error": None,
        "error_code": None,
    }
