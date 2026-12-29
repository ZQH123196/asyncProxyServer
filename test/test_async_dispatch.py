"""转发任务必须是异步入口，容量不得被小常量卡死。

怕的是：有人把入口改回同步函数，Starlette 的 BackgroundTasks 又把它丢回
anyio 默认线程池（40），并发被一个与业务无关的数字卡住，上游永远喂不满。
"""

import asyncio
import inspect
import threading


def test_hard_tts_work_is_coroutine(isolated_runtime):
    assert inspect.iscoroutinefunction(isolated_runtime.runtime.hard_tts_work)


def test_blocking_body_runs_on_dedicated_executor(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    seen = []

    def blocking(task_id, raw_body):
        seen.append((task_id, raw_body, threading.current_thread().name))

    monkeypatch.setattr(runtime.mutex_runner, "run_blocking", blocking)
    asyncio.run(runtime.hard_tts_work("t-async", b"{}"))

    assert len(seen) == 1
    task_id, raw_body, thread_name = seen[0]
    assert (task_id, raw_body) == ("t-async", b"{}")
    assert thread_name.startswith("tts-task")


def test_capacity_is_not_a_small_constant(isolated_runtime):
    runtime = isolated_runtime.runtime
    assert runtime.thread_pool._max_workers == isolated_runtime.env.max_concurrent_tasks
    assert isolated_runtime.env.max_concurrent_tasks >= 256
