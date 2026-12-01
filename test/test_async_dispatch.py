"""转发任务必须是异步入口，容量不得被小常量卡死。

怕的是：有人把入口改回同步函数，Starlette 的 BackgroundTasks 又把它丢回
anyio 默认线程池（40），并发被一个与业务无关的数字卡住，上游永远喂不满。
"""

import asyncio
import inspect
import threading


def test_hard_tts_work_is_coroutine(isolated_main):
    assert inspect.iscoroutinefunction(isolated_main.hard_tts_work)


def test_blocking_body_runs_on_dedicated_executor(isolated_main, monkeypatch):
    main = isolated_main
    seen = []

    def blocking(task_id, raw_body):
        seen.append((task_id, raw_body, threading.current_thread().name))

    monkeypatch.setattr(main, "_hard_tts_work_blocking", blocking)
    asyncio.run(main.hard_tts_work("t-async", b"{}"))

    assert len(seen) == 1
    task_id, raw_body, thread_name = seen[0]
    assert (task_id, raw_body) == ("t-async", b"{}")
    assert thread_name.startswith("tts-task")


def test_capacity_is_not_a_small_constant(isolated_main):
    main = isolated_main
    assert main._TASK_EXECUTOR._max_workers == main.MAX_CONCURRENT_TASKS
    assert main.MAX_CONCURRENT_TASKS >= 256
