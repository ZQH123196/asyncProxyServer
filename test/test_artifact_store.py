"""ArtifactStore 深模块：路径安全校验、文件读写删除与清理循环。"""

import os
import time
from pathlib import Path

import pytest

from artifact_store import ArtifactDeleteError, ArtifactStore, normalize_submit_task_id
from retention import RetentionPolicy
from task_store import TaskStore


def _policy():
    return RetentionPolicy(
        start=0.80,
        limit=0.90,
        critical=0.95,
        floor_seconds=300,
        max_seconds=1800,
        success_ttl_seconds=3600,
    )


def _store(tmp_path, *, disk_usage=None, clock=None, events=None, tasks=None, policy=None):
    audio = tmp_path / "audio"
    audio.mkdir(exist_ok=True)
    store = ArtifactStore(
        str(audio),
        policy or _policy(),
        tasks or TaskStore(),
        on_event=(lambda e, **p: events.append((e, p))) if events is not None else None,
        disk_usage_fn=disk_usage,
        clock=clock,
    )
    return store, audio


def test_normalize_submit_task_id_is_lenient():
    assert normalize_submit_task_id("") == ""
    assert normalize_submit_task_id("../dir/foo.wav") == "foo"
    assert normalize_submit_task_id("  ../dir/foo  ") == "foo"
    assert normalize_submit_task_id("a/b/c") == "c"
    assert normalize_submit_task_id("x.WAV") == "x"
    assert normalize_submit_task_id("..") == ".."


def test_strict_task_id_rejects_traversal_and_wav_suffix():
    for raw in ("", ".", "..", "../x", "a/b", "a\\b", "x.wav", " x", "x "):
        with pytest.raises(ValueError):
            ArtifactStore.validate_strict_task_id(raw)

    assert ArtifactStore.validate_strict_task_id("ok-task_1") == "ok-task_1"


def test_resolve_download_opus_only_allows_opus_inside_audio_dir(tmp_path):
    store, audio = _store(tmp_path)

    assert store.resolve_download_opus("ok.opus") == audio / "ok.opus"
    for raw in ("source.wav", "request.txt", "../ok.opus", "a/b.opus", ".."):
        with pytest.raises(ValueError):
            store.resolve_download_opus(raw)


def test_resolve_download_opus_confines_symlink_escape(tmp_path):
    store, audio = _store(tmp_path)
    outside = tmp_path / "outside.opus"
    outside.write_bytes(b"secret")
    link = audio / "escape.opus"
    os.symlink(outside, link)
    # 符号链接解析后父目录逃出 AUDIO_DIR：纵深校验必须拒绝
    with pytest.raises(ValueError):
        store.resolve_download_opus("escape.opus")

    # 输入带目录段一律拒绝
    with pytest.raises(ValueError):
        store.resolve_download_opus("../outside.opus")


def test_write_and_delete_artifacts_in_extension_order(tmp_path):
    store, audio = _store(tmp_path)

    store.write_input_text("t1", "文本")
    store.write_wav("t1", b"RIFF")
    store.opus_path("t1").write_bytes(b"OggS")
    (audio / "other.opus").write_bytes(b"x")

    deleted = store.delete_task_artifacts("t1")

    assert deleted == ["t1.wav", "t1.opus", "t1.txt"]
    assert not (audio / "t1.wav").exists()
    assert (audio / "other.opus").exists()


def test_delete_missing_returns_empty_list(tmp_path):
    store, _ = _store(tmp_path)
    assert store.delete_task_artifacts("missing") == []


def test_delete_wav_removes_only_wav_and_keeps_opus_and_txt(tmp_path):
    store, audio = _store(tmp_path)
    store.write_input_text("t1", "文本")
    store.write_wav("t1", b"RIFF")
    store.opus_path("t1").write_bytes(b"OggS")

    assert store.delete_wav("t1") is True

    assert not (audio / "t1.wav").exists()
    assert (audio / "t1.opus").exists()
    assert (audio / "t1.txt").exists()
    # 再删一次幂等：文件已不存在不报错
    assert store.delete_wav("t1") is False


def test_delete_task_artifacts_tolerates_predeleted_wav_idempotently(tmp_path):
    store, audio = _store(tmp_path)
    store.write_input_text("t1", "文本")
    store.opus_path("t1").write_bytes(b"OggS")
    assert not (audio / "t1.wav").exists()

    assert store.delete_task_artifacts("t1") == ["t1.opus", "t1.txt"]
    assert store.delete_task_artifacts("t1") == []


def test_delete_wav_rejects_path_traversal_without_touching_outside(tmp_path):
    store, _ = _store(tmp_path)
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"RIFF")

    with pytest.raises(ValueError):
        store.delete_wav("../outside")

    assert outside.exists()


def test_delete_wav_oserror_raises_artifact_delete_error(tmp_path, monkeypatch):
    store, audio = _store(tmp_path, events=[])
    store.write_wav("t1", b"RIFF")

    def boom(path):
        raise OSError("locked")

    monkeypatch.setattr(os, "remove", boom)

    with pytest.raises(ArtifactDeleteError) as ctx:
        store.delete_wav("t1")
    assert ctx.value.file_name == "t1.wav"
    assert ctx.value.task_id == "t1"


def test_cleanup_short_ttl_reclaims_success_opus_and_txt(tmp_path):
    now = 1_700_000_000.0
    tasks = TaskStore()
    tasks.submit("t-old", b"{}")
    tasks.finish("t-old", "/download/t-old.opus")
    tasks.submit("t-fresh", b"{}")
    tasks.finish("t-fresh", "/download/t-fresh.opus")

    store, audio = _store(
        tmp_path,
        tasks=tasks,
        policy=RetentionPolicy(0.80, 0.90, 0.95, 300, 1800, 60),
        clock=lambda: now,
        disk_usage=lambda _: (1000, 500, 500),
    )
    for name, age in (
        ("t-old.opus", 61),
        ("t-old.txt", 61),
        ("t-fresh.opus", 59),
        ("t-fresh.txt", 59),
    ):
        path = audio / name
        path.write_bytes(b"x")
        os.utime(path, (now - age, now - age))

    store.cleanup_once()

    assert not (audio / "t-old.opus").exists()
    assert not (audio / "t-old.txt").exists()
    assert (audio / "t-fresh.opus").exists()
    assert (audio / "t-fresh.txt").exists()


def test_delete_oserror_raises_artifact_delete_error(tmp_path, monkeypatch):
    store, audio = _store(tmp_path, events=[])
    (audio / "t1.opus").write_bytes(b"x")

    original_remove = os.remove

    def boom(path):
        if str(path).endswith(".opus"):
            raise OSError("locked")
        original_remove(path)

    monkeypatch.setattr(os, "remove", boom)

    with pytest.raises(ArtifactDeleteError) as ctx:
        store.delete_task_artifacts("t1")
    assert ctx.value.file_name == "t1.opus"
    assert ctx.value.task_id == "t1"


def test_cleanup_expires_files_by_injected_clock_and_disk_usage(tmp_path):
    now = 1_700_000_000.0
    events = []
    tasks = TaskStore()
    tasks.submit("t-old", b"{}")
    tasks.finish("t-old", "/download/t-old.opus")
    tasks.submit("t-fresh", b"{}")
    tasks.finish("t-fresh", "/download/t-fresh.opus")

    store, audio = _store(
        tmp_path,
        tasks=tasks,
        events=events,
        clock=lambda: now,
        disk_usage=lambda _: (1000, 500, 500),
    )
    old = audio / "t-old.opus"
    fresh = audio / "t-fresh.opus"
    old.write_bytes(b"a")
    fresh.write_bytes(b"b")
    os.utime(old, (now - 3700, now - 3700))
    os.utime(fresh, (now - 100, now - 100))

    usage = store.cleanup_once()

    assert usage == 0.5
    assert not old.exists()
    assert fresh.exists()
    assert any(name == "cleanup_expired_files" for name, _ in events)


def test_cleanup_keeps_pending_and_running_tasks(tmp_path):
    """活跃集合含 pending 与 running：执行中的任务产物必须受清理保护。"""
    now = time.time()
    tasks = TaskStore()
    tasks.submit("t-pending", b"{}")
    tasks.submit("t-running", b"{}")
    tasks.mark_running("t-running")

    store, audio = _store(
        tmp_path,
        tasks=tasks,
        clock=lambda: now,
        disk_usage=lambda _: (1000, 500, 500),
    )
    pending = audio / "t-pending.opus"
    running = audio / "t-running.opus"
    pending.write_bytes(b"a")
    running.write_bytes(b"b")
    os.utime(pending, (now - 99999, now - 99999))
    os.utime(running, (now - 99999, now - 99999))

    store.cleanup_once()

    assert pending.exists()
    assert running.exists()


def test_cleanup_forced_reclaim_removes_failed_first(tmp_path):
    now = time.time()
    tasks = TaskStore()
    tasks.submit("t-fail", b"{}")
    tasks.fail("t-fail", "boom")
    tasks.submit("t-new", b"{}")
    tasks.finish("t-new", "/download/t-new.opus")
    tasks.submit("t-old", b"{}")
    tasks.finish("t-old", "/download/t-old.opus")

    events = []
    # critical 已过：用量 0.96，目标回收到 0.90（释放 60 字节）
    store, audio = _store(
        tmp_path,
        tasks=tasks,
        events=events,
        clock=lambda: now,
        disk_usage=lambda _: (1000, 960, 40),
    )
    for name, mtime in (
        ("t-fail.opus", now - 10),
        ("t-new.opus", now - 20),
        ("t-old.opus", now - 30),
    ):
        path = audio / name
        path.write_bytes(b"x" * 30)
        os.utime(path, (mtime, mtime))

    store.cleanup_once()

    # 目标释放 60 字节（960 - 900）：失败产物先删（t-fail），再按同类最旧删 t-old。
    forced = [p for name, p in events if name == "cleanup_forced_reclaim"]
    assert forced and forced[0]["forced_count"] == 2
    assert forced[0]["sample"] == ["t-fail.opus", "t-old.opus"]
    assert not (audio / "t-fail.opus").exists()
    assert not (audio / "t-old.opus").exists()
    assert (audio / "t-new.opus").exists()


def test_cleanup_loop_records_disk_state_transitions(tmp_path):
    import asyncio

    events = []
    store, _ = _store(
        tmp_path,
        events=events,
        clock=lambda: time.time(),
        disk_usage=lambda _: (1000, 500, 500),
    )

    async def run():
        task = asyncio.create_task(store.run_cleanup_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    store._cleanup_interval = 0.01
    asyncio.run(run())

    names = [name for name, _ in events]
    assert "cleanup_disk_state" in names
    assert store.last_disk_state == "normal"
