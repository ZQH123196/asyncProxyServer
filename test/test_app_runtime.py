"""main 薄装配层：导入期零副作用、create_runtime/create_app 进程内隔离、lifespan 收尾。"""

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import main
from env_config import ServerEnv
from retention import RetentionPolicy


def _env(tmp_path: Path, *, max_workers: int = 8) -> ServerEnv:
    audio = tmp_path / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    return ServerEnv(
        host="127.0.0.1",
        port=6006,
        sglang_url="http://127.0.0.1:1/v1/audio/speech",
        sglang_timeout_seconds=60,
        sglang_max_attempts=3,
        audio_dir=str(audio),
        retention=RetentionPolicy(0.8, 0.9, 0.95, 300, 1800, 3600),
        max_concurrent_tasks=max_workers,
        encode_concurrency=2,
        opus_compression_level=5,
    )


class _Sink:
    def __init__(self):
        self.lines = []
        self.closed = False

    def write_line(self, line):
        self.lines.append(line)

    def close(self):
        self.closed = True


@pytest.mark.main_subprocess
def test_import_main_has_no_side_effects(tmp_path):
    """import main 不读环境、不建目录、不起线程、不退出进程。"""
    probe = tmp_path / "audio"
    code = (
        "import os, sys, threading; "
        "before = threading.active_count(); "
        "import main; "
        "print(os.path.exists(sys.argv[1]), threading.active_count() - before, hasattr(main, 'app'))"
    )
    env = dict(os.environ, AUDIO_DIR=str(probe))
    env.pop("PYTEST_CURRENT_TEST", None)
    result = subprocess.run(
        [sys.executable, "-c", code, str(probe)],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False 0 False"


def test_create_app_isolates_two_runtimes(tmp_path):
    """两个 runtime 各自独立任务表、产物目录与 WS/HTTP 路由闭包。"""
    sink_a, sink_b = _Sink(), _Sink()
    rt_a = main.create_runtime(_env(tmp_path / "a"), log_sink=sink_a)
    rt_b = main.create_runtime(_env(tmp_path / "b"), log_sink=sink_b)
    try:
        app_a = main.create_app(rt_a)
        app_b = main.create_app(rt_b)

        assert app_a is not app_b
        rt_a.tasks.submit("t1", b"{}")
        rt_a.tasks.finish("t1", "/download/t1.opus")

        assert rt_a.query_task("t1")["status"] == "success"
        assert rt_b.query_task("t1")["status"] == "failed"
        assert rt_a.artifact_store.audio_dir != rt_b.artifact_store.audio_dir
        assert rt_a.tasks is not rt_b.tasks
    finally:
        rt_a.close()
        rt_b.close()


def test_runtime_close_closes_backend_threadpool_and_sink(tmp_path):
    sink = _Sink()
    env = _env(tmp_path)
    closed = []

    class Backend:
        name = "sglang"
        max_attempts = 1

        def close(self):
            closed.append(True)

    runtime = main.create_runtime(env, log_sink=sink, backend=Backend())
    runtime.close()
    runtime.close()  # 幂等

    assert closed == [True]
    assert sink.closed is True
    assert runtime.thread_pool._shutdown is True


def test_lifespan_cancels_background_loops_and_closes_runtime(tmp_path):
    sink = _Sink()
    runtime = main.create_runtime(_env(tmp_path), log_sink=sink)
    app = main.create_app(runtime)

    async def scenario():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.05)
            return asyncio.all_tasks()

    asyncio.run(scenario())

    assert sink.closed is True
    assert runtime.thread_pool._shutdown is True
    with pytest.raises(RuntimeError):
        runtime.ensure_open()


def test_lifespan_runs_cleanup_and_snapshot_loops(tmp_path):
    sink = _Sink()
    runtime = main.create_runtime(_env(tmp_path), log_sink=sink)
    runtime.snapshot_interval = 0.01
    app = main.create_app(runtime)

    async def scenario():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert any("heartbeat" in line for line in sink.lines)


def test_proxy_start_tts_rejects_empty_task_id_after_normalization(isolated_runtime):
    class _FakeRequest:
        async def body(self):
            return b"{}"

    from fastapi import HTTPException

    async def expect_error():
        with pytest.raises(HTTPException) as ctx:
            await isolated_runtime.app.state.proxy_start_tts(_FakeRequest(), "  ")
        return ctx.value

    exc = asyncio.run(expect_error())
    assert exc.status_code == 400


def test_proxy_start_tts_normalizes_task_id(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    seen = []

    async def fake(task_id, raw_body):
        seen.append(task_id)
        return "unused"

    from executor import Executor

    monkeypatch.setattr(runtime, "executor", Executor(runtime.tasks, fake))

    class _FakeRequest:
        async def body(self):
            return b"{}"

    async def scenario():
        response = await isolated_runtime.app.state.proxy_start_tts(_FakeRequest(), "dir/t.wav")
        await runtime.executor.drain()
        return response

    assert asyncio.run(scenario()) == {"task_id": "t", "status": "pending"}
    assert seen == ["t"]


def test_download_and_delete_routes_are_bound_to_runtime_artifacts(isolated_runtime):
    runtime = isolated_runtime.runtime
    audio = runtime.artifact_store.audio_dir
    (audio / "ok.opus").write_bytes(b"OggS")

    response = isolated_runtime.app.state.download_artifact("ok.opus")
    assert response.media_type == "audio/opus"
    assert Path(response.path) == audio / "ok.opus"

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ctx:
        isolated_runtime.app.state.download_artifact("missing.opus")
    assert ctx.value.status_code == 404

    deleted = isolated_runtime.app.state.delete_artifacts("ok")
    assert deleted == {"task_id": "ok", "deleted": ["ok.opus"]}


def test_single_failure_logs_task_failed_once(isolated_runtime, monkeypatch):
    """单次任务失败只记一条 task_failed + 一条 trace，由 Executor.on_failure 统一。"""
    from tts_backends import TtsBackendError

    runtime = isolated_runtime.runtime
    sink = isolated_runtime.sink

    def failing_backend(raw_body):
        raise TtsBackendError("upstream down", "tts_upstream_http_error")

    monkeypatch.setattr(runtime.tts_pipeline._backend, "generate", failing_backend)

    async def scenario():
        await runtime.executor.submit("t-fail-log", b'{"input": "hi"}')
        return await runtime.executor.wait("t-fail-log")

    record = asyncio.run(scenario())

    failed_lines = [
        line for line in sink.lines
        if " task_failed " in line and "task_failed_trace" not in line
    ]
    assert len(failed_lines) == 1, failed_lines
    assert any("task_failed_trace" in line for line in sink.lines)
    assert record.status == "failed"
    assert record.error_code == "tts_upstream_http_error"
    # 管线成功/失败不再自行重复 mark_running：执行器负责 running 状态
    assert runtime.tasks.query("t-fail-log").status == "failed"


def test_lifespan_startup_rejects_reused_closed_runtime(tmp_path):
    runtime = main.create_runtime(_env(tmp_path), log_sink=_Sink())
    app = main.create_app(runtime)
    runtime.close()

    async def scenario():
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(RuntimeError):
        asyncio.run(scenario())


def test_cleanup_loop_does_not_raise_after_runtime_close_with_cancelled_tasks(tmp_path):
    sink = _Sink()
    runtime = main.create_runtime(_env(tmp_path), log_sink=sink)
    app = main.create_app(runtime)

    async def scenario():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert sink.closed
