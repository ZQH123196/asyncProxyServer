"""P-B1 回归：running 状态必须被清理保护集合与心跳快照计入。"""

import asyncio

import pytest


def test_task_ids_by_status_includes_running_tasks(isolated_main):
    main = isolated_main
    main._TASKS.submit("t-running", b"{}")
    main._TASKS.mark_running("t-running")
    main._TASKS.submit("t-pending", b"{}")
    main._TASKS.submit("t-failed", b"{}")
    main._TASKS.fail("t-failed", "boom")

    failed_ids, active_ids = main._task_ids_by_status()

    assert failed_ids == {"t-failed"}
    assert active_ids == {"t-pending", "t-running"}


def test_cleanup_keeps_running_task_artifacts_even_under_disk_pressure(isolated_main, monkeypatch):
    main = isolated_main
    main._TASKS.submit("t-running", b"{}")
    main._TASKS.mark_running("t-running")
    audio_dir = main.AUDIO_DIR
    artifacts = []
    for extension in main.AUDIO_EXTS:
        path = f"{audio_dir}/t-running{extension}"
        with open(path, "wb") as stream:
            stream.write(b"x")
        artifacts.append(path)

    # 用量 96% 触发强制回收；运行中任务的文件仍须被保护。
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: (1000, 960, 40))

    main._cleanup_once()

    for path in artifacts:
        assert main.os.path.exists(path)


def test_snapshot_counts_running_tasks_with_running_status(isolated_main, monkeypatch):
    main = isolated_main
    main._TASKS.submit("t-running", b"{}")
    main._TASKS.mark_running("t-running")

    calls = []

    def recording_log_event(event, **payload):
        calls.append((event, payload))

    class _StopLoop(BaseException):
        pass

    async def stop_after_one_round(_interval):
        raise _StopLoop

    monkeypatch.setattr(main, "log_event", recording_log_event)
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_one_round)

    with pytest.raises(_StopLoop):
        asyncio.run(main.snapshot_running_tasks_loop())

    snapshots = [payload for event, payload in calls if event == "running_tasks_snapshot"]
    assert len(snapshots) == 1
    assert snapshots[0]["count"] == 1
    assert snapshots[0]["tasks"] == [{"task_id": "t-running", "status": "running"}]
