"""同一 task_id 的执行互斥与重跑。

怕的是：同一 task_id 被重复提交时两个执行体同时跑，并发写 `<id>.wav/.opus`，
产物互相覆盖。而单纯「丢弃后到者」又会留下「任务字典里永远是 pending」——
提交接口已经把它重置为 pending 了。

本文件直接针对 TaskMutexRunner 深模块做快速确定性单测，另加两条经真实
Executor 的接力回归。
"""

import asyncio
import threading
import time

from task_mutex import MAX_RERUN_ROUNDS, TaskMutexRunner


def _status(runtime, task_id):
    record = runtime.tasks.query(task_id).as_mapping()
    return None if record is None else record["status"]


def test_same_task_never_runs_twice_concurrently():
    inside = []
    overlap = []
    lock = threading.Lock()
    release = threading.Event()

    def slow(task_id, raw_body):
        with lock:
            inside.append(task_id)
            if len(inside) > 1:
                overlap.append(task_id)
        release.wait(timeout=3)
        with lock:
            inside.remove(task_id)

    runner = TaskMutexRunner(slow)
    first = threading.Thread(target=runner.run_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    assert runner.run_blocking("same", b'{"v":2}') is None
    assert runner.is_running("same")
    assert runner.has_pending_rerun("same")
    release.set()
    first.join(timeout=5)

    assert overlap == []
    assert not runner.is_running("same")
    assert not runner.has_pending_rerun("same")


def test_later_submission_is_rerun_with_its_own_body():
    seen = []
    gate = threading.Event()

    def slow(task_id, raw_body):
        seen.append(raw_body)
        if len(seen) == 1:
            gate.wait(timeout=3)

    runner = TaskMutexRunner(slow)
    first = threading.Thread(target=runner.run_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    assert runner.run_blocking("same", b'{"v":2}') is None
    gate.set()
    first.join(timeout=5)

    assert seen == [b'{"v":1}', b'{"v":2}']


def test_rerun_uses_latest_body_when_submitted_many_times():
    seen = []
    gate = threading.Event()

    def slow(task_id, raw_body):
        seen.append(raw_body)
        if len(seen) == 1:
            gate.wait(timeout=3)

    runner = TaskMutexRunner(slow)
    first = threading.Thread(target=runner.run_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    for version in (2, 3, 4):
        assert runner.run_blocking("same", f'{{"v":{version}}}'.encode()) is None
    gate.set()
    first.join(timeout=5)

    assert seen == [b'{"v":1}', b'{"v":4}']


def test_task_slot_is_released_after_failure():
    # 怕的是：执行体抛异常后占位不释放，该 task_id 之后永远跑不了。
    calls = []

    def boom(task_id, raw_body):
        calls.append(task_id)
        raise RuntimeError("生成失败")

    runner = TaskMutexRunner(boom)
    try:
        runner.run_blocking("retry-me", b"{}")
    except RuntimeError:
        pass

    assert not runner.is_running("retry-me")
    assert not runner.has_pending_rerun("retry-me")

    # 换掉工作体后同 task_id 必须能真正执行，而不是被当成「已在跑」
    runner._work_fn = lambda tid, body: calls.append("retried") or "done"
    assert runner.run_blocking("retry-me", b"{}") == "done"
    assert calls == ["retry-me", "retried"]


def test_different_task_ids_run_concurrently():
    ran = []
    lock = threading.Lock()

    def work(task_id, raw_body):
        with lock:
            ran.append(task_id)

    runner = TaskMutexRunner(work)
    threads = [
        threading.Thread(target=runner.run_blocking, args=(f"t{index}", b"{}"))
        for index in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(ran) == ["t0", "t1", "t2"]


def test_failure_with_queued_rerun_releases_the_slot():
    # 回归（假绿教训）：上一版「有重跑排队时抛异常」只会 pop 重跑、不释放占位，
    # 该 task_id 之后永远被判为 ALREADY_RUNNING，再也没有人执行。
    gate = threading.Event()
    attempts = []

    def boom_after_queue(task_id, raw_body):
        attempts.append(raw_body)
        if len(attempts) == 1:
            gate.wait(timeout=3)   # 让后到者有时间排队
            raise RuntimeError("生成失败")
        return "ok"

    runner = TaskMutexRunner(boom_after_queue)
    raised = []

    def run_first():
        try:
            runner.run_blocking("hazard", b'{"v":1}')
        except RuntimeError as error:
            raised.append(error)

    first = threading.Thread(target=run_first)
    first.start()
    time.sleep(0.1)
    assert runner.run_blocking("hazard", b'{"v":2}') is None   # 排队待重跑
    gate.set()
    first.join(timeout=5)

    assert raised, "第一轮应当抛出"
    assert not runner.is_running("hazard")
    assert not runner.has_pending_rerun("hazard")

    # 关键断言：之后再提交必须真的执行，而不是被当成「已在跑」
    assert runner.run_blocking("hazard", b'{"v":3}') == "ok"
    assert attempts[-1] == b'{"v":3}'


def test_rerun_rounds_are_capped():
    # 怕的是：调用方疯狂重复提交同一 task_id，执行体被无限重跑，长期占住线程与编码信号量。
    rounds = []
    runner = None

    def always_resubmit(task_id, raw_body):
        rounds.append(raw_body)
        # 每一轮执行期间都再提交一次：模拟调用方持续重试
        runner.run_blocking(task_id, f'{{"v":{len(rounds)}}}'.encode())

    runner = TaskMutexRunner(always_resubmit)
    runner.run_blocking("spam", b'{"v":0}')

    assert len(rounds) == MAX_RERUN_ROUNDS
    assert not runner.is_running("spam")
    assert not runner.has_pending_rerun("spam")


def test_events_are_emitted_for_queue_rerun_and_cap():
    events = []
    runner = None

    def always_resubmit(task_id, raw_body):
        if len(events) < 10:
            runner.run_blocking(task_id, b'{"v":1}')

    runner = TaskMutexRunner(always_resubmit, max_rerun_rounds=2, on_event=lambda e, **p: events.append(e))
    runner.run_blocking("spam", b'{"v":0}')

    assert "task_rerun" in events
    assert "task_rerun_capped" in events


def test_on_rerun_start_runs_only_before_relay_rounds():
    timeline = []
    gate = threading.Event()

    def slow(task_id, raw_body):
        timeline.append(("work", raw_body))
        if raw_body == b'{"v":1}':
            gate.wait(timeout=3)

    runner = TaskMutexRunner(
        slow,
        on_rerun_start=lambda task_id: timeline.append(("rerun_start", task_id)),
    )
    first = threading.Thread(target=runner.run_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    assert runner.run_blocking("same", b'{"v":2}') is None
    gate.set()
    first.join(timeout=5)

    assert timeline == [
        ("work", b'{"v":1}'),
        ("rerun_start", "same"),
        ("work", b'{"v":2}'),
    ]


def test_resubmit_through_executor_never_writes_empty_success(isolated_runtime, monkeypatch):
    """同一 task_id 运行中经真实执行器再次提交：接力续跑，终态只写有效产物路径。

    怕的是：后到执行体拿到 ALREADY_RUNNING -> None，被旧代码变成空串后写
    finish(task_id, "")，把正在跑/排队的任务覆盖成 status=success 且 result 为空。
    """
    runtime = isolated_runtime.runtime
    task_id = "dup-exec"
    first_started = threading.Event()
    release_first = threading.Event()
    late_observed = threading.Event()
    seen = []
    finish_results = []
    blocking_returns = []

    original_begin = runtime.mutex_runner._begin

    def observing_begin(tid, raw_body):
        outcome = original_begin(tid, raw_body)
        if not outcome:
            late_observed.set()
        return outcome

    original_finish = runtime.tasks.finish

    def recording_finish(tid, result):
        finish_results.append((tid, result))
        original_finish(tid, result)

    original_blocking = runtime.mutex_runner.run_blocking

    def recording_blocking(tid, raw_body):
        result = original_blocking(tid, raw_body)
        blocking_returns.append((raw_body, result))
        return result

    def fake_run(tid, raw_body):
        seen.append(raw_body)
        if len(seen) == 1:
            first_started.set()
            assert release_first.wait(timeout=3)
        return f"/download/{tid}.opus"

    monkeypatch.setattr(runtime.mutex_runner, "_begin", observing_begin)
    monkeypatch.setattr(runtime.tasks, "finish", recording_finish)
    monkeypatch.setattr(runtime.mutex_runner, "run_blocking", recording_blocking)
    monkeypatch.setattr(runtime.tts_pipeline, "execute", fake_run)

    async def scenario():
        loop = asyncio.get_running_loop()
        await runtime.executor.submit(task_id, b'{"v":1}')
        assert await loop.run_in_executor(None, first_started.wait, 3)
        await runtime.executor.submit(task_id, b'{"v":2}')
        assert await loop.run_in_executor(None, late_observed.wait, 3)
        release_first.set()
        await asyncio.wait_for(runtime.executor.drain(), timeout=5)

    asyncio.run(scenario())

    record = runtime.query_task(task_id)
    assert seen == [b'{"v":1}', b'{"v":2}']
    assert finish_results == [(task_id, f"/download/{task_id}.opus")]
    assert all(result != "" for _, result in finish_results)
    assert record["status"] == "success"
    assert record["result"].endswith(".opus")
    assert (b'{"v":2}', None) in blocking_returns
    assert (b'{"v":1}', f"/download/{task_id}.opus") in blocking_returns
    assert not runtime.mutex_runner.is_running(task_id)
    assert not runtime.mutex_runner.has_pending_rerun(task_id)


def test_rerun_round_restores_running_after_concurrent_resubmit(isolated_runtime, monkeypatch):
    """并发重提把任务状态回退到 pending 后，接力轮开头必须恢复 running。"""
    runtime = isolated_runtime.runtime
    task_id = "rerun-running"
    first_started = threading.Event()
    release_first = threading.Event()
    rollback_done = threading.Event()
    observed_statuses = []

    original_rollback = runtime.tasks.rollback_running

    def recording_rollback(tid, previous):
        original_rollback(tid, previous)
        rollback_done.set()

    monkeypatch.setattr(runtime.tasks, "rollback_running", recording_rollback)

    def fake_run(tid, raw_body):
        if not observed_statuses:
            observed_statuses.append(runtime.tasks.query(tid).status)
            first_started.set()
            assert release_first.wait(timeout=3)
        else:
            observed_statuses.append(runtime.tasks.query(tid).status)
        return f"/download/{tid}.opus"

    monkeypatch.setattr(runtime.tts_pipeline, "execute", fake_run)

    async def scenario():
        loop = asyncio.get_running_loop()
        await runtime.executor.submit(task_id, b'{"v":1}')
        assert await loop.run_in_executor(None, first_started.wait, 3)
        assert runtime.query_task(task_id)["status"] == "running"
        await runtime.executor.submit(task_id, b'{"v":2}')
        assert await loop.run_in_executor(None, rollback_done.wait, 3)
        assert runtime.query_task(task_id)["status"] == "pending"
        release_first.set()
        await asyncio.wait_for(runtime.executor.drain(), timeout=5)

    asyncio.run(scenario())

    assert observed_statuses == ["running", "running"]
    assert runtime.query_task(task_id)["status"] == "success"


def test_failed_task_through_executor_releases_slot_for_resubmit(isolated_runtime, monkeypatch):
    """先到者异常：执行器写 failed、占位释放，后续同 task_id 提交能正常完成。"""
    runtime = isolated_runtime.runtime
    task_id = "fail-exec"
    attempts = []

    def flaky(tid, raw_body):
        attempts.append(raw_body)
        if raw_body == b'{"v":1}':
            raise RuntimeError("上游 500")
        return f"/download/{tid}.opus"

    monkeypatch.setattr(runtime.tts_pipeline, "execute", flaky)

    async def scenario():
        await runtime.executor.submit(task_id, b'{"v":1}')
        failed = await asyncio.wait_for(runtime.executor.wait(task_id), timeout=5)
        assert failed.status == "failed"
        assert "上游 500" in failed.error
        assert not runtime.mutex_runner.is_running(task_id)
        assert not runtime.mutex_runner.has_pending_rerun(task_id)
        await runtime.executor.submit(task_id, b'{"v":2}')
        return await asyncio.wait_for(runtime.executor.wait(task_id), timeout=5)

    succeeded = asyncio.run(scenario())

    assert attempts == [b'{"v":1}', b'{"v":2}']
    assert succeeded.status == "success"
    assert succeeded.result == f"/download/{task_id}.opus"
    assert not runtime.mutex_runner.is_running(task_id)
    assert not runtime.mutex_runner.has_pending_rerun(task_id)
