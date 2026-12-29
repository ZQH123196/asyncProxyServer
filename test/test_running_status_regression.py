"""P-B1 回归：running 状态必须被清理保护集合与心跳快照计入。"""

import asyncio

import pytest

from artifact_store import AUDIO_EXTS


def test_task_ids_by_status_includes_running_tasks(isolated_runtime):
    runtime = isolated_runtime.runtime
    tasks = runtime.tasks
    tasks.submit("t-running", b"{}")
    tasks.mark_running("t-running")
    tasks.submit("t-pending", b"{}")
    tasks.submit("t-failed", b"{}")
    tasks.fail("t-failed", "boom")

    failed_ids, active_ids = runtime.artifact_store._task_ids_by_status()

    assert failed_ids == {"t-failed"}
    assert active_ids == {"t-pending", "t-running"}


def test_cleanup_keeps_running_task_artifacts_even_under_disk_pressure(isolated_runtime):
    runtime = isolated_runtime.runtime
    tasks = runtime.tasks
    tasks.submit("t-running", b"{}")
    tasks.mark_running("t-running")
    audio_dir = runtime.artifact_store.audio_dir
    artifacts = []
    for extension in AUDIO_EXTS:
        path = audio_dir / f"t-running{extension}"
        path.write_bytes(b"x")
        artifacts.append(path)

    # 用量 96% 触发强制回收；运行中任务的文件仍须被保护。
    runtime.artifact_store._disk_usage = lambda _: (1000, 960, 40)

    runtime.artifact_store.cleanup_once()

    for path in artifacts:
        assert path.exists()


def test_snapshot_counts_running_tasks_with_running_status(isolated_runtime, monkeypatch):
    import main

    runtime = isolated_runtime.runtime
    runtime.tasks.submit("t-running", b"{}")
    runtime.tasks.mark_running("t-running")

    calls = []

    def recording_log_event(event, **payload):
        calls.append((event, payload))

    class _StopLoop(BaseException):
        pass

    async def stop_after_one_round(_interval):
        raise _StopLoop

    runtime.log_event = recording_log_event
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_one_round)

    with pytest.raises(_StopLoop):
        asyncio.run(runtime.run_snapshot_loop())

    snapshots = [payload for event, payload in calls if event == "running_tasks_snapshot"]
    assert len(snapshots) == 1
    assert snapshots[0]["count"] == 1
    assert snapshots[0]["tasks"] == [{"task_id": "t-running", "status": "running"}]
