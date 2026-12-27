"""同一 task_id 的执行互斥与重跑。

怕的是：同一 task_id 被重复提交时两个执行体同时跑，并发写 `<id>.wav/.opus`，
产物互相覆盖。而单纯「丢弃后到者」又会留下「任务字典里永远是 pending」——
提交接口已经把它重置为 pending 了。
"""

import asyncio
import os
import threading
import time


def _status(main, task_id):
    record = main._query_task(task_id)
    return None if record is None else record["status"]


def test_same_task_never_runs_twice_concurrently(isolated_main, monkeypatch):
    main = isolated_main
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

    monkeypatch.setattr(main, "_run_tts_task", slow)

    first = threading.Thread(target=main._hard_tts_work_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    main._hard_tts_work_blocking("same", b'{"v":2}')   # 应记为待重跑并返回
    release.set()
    first.join(timeout=5)

    assert overlap == []


def test_later_submission_is_rerun_with_its_own_body(isolated_main, monkeypatch):
    # 怕的是：后到者被丢掉，它的那次提交无人服务，库里永远 pending。
    main = isolated_main
    seen = []
    gate = threading.Event()

    def slow(task_id, raw_body):
        seen.append(raw_body)
        if len(seen) == 1:
            gate.wait(timeout=3)

    monkeypatch.setattr(main, "_run_tts_task", slow)

    first = threading.Thread(target=main._hard_tts_work_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    main._hard_tts_work_blocking("same", b'{"v":2}')
    gate.set()
    first.join(timeout=5)

    assert seen == [b'{"v":1}', b'{"v":2}']


def test_rerun_uses_latest_body_when_submitted_many_times(isolated_main, monkeypatch):
    main = isolated_main
    seen = []
    gate = threading.Event()

    def slow(task_id, raw_body):
        seen.append(raw_body)
        if len(seen) == 1:
            gate.wait(timeout=3)

    monkeypatch.setattr(main, "_run_tts_task", slow)

    first = threading.Thread(target=main._hard_tts_work_blocking, args=("same", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    for version in (2, 3, 4):
        main._hard_tts_work_blocking("same", f'{{"v":{version}}}'.encode())
    gate.set()
    first.join(timeout=5)

    assert seen == [b'{"v":1}', b'{"v":4}']


def test_task_slot_is_released_after_failure(isolated_main, monkeypatch):
    # 怕的是：执行体抛异常后占位不释放，该 task_id 之后永远跑不了。
    main = isolated_main

    def boom(task_id, raw_body):
        raise RuntimeError("生成失败")

    monkeypatch.setattr(main, "_run_tts_task", boom)

    try:
        main._hard_tts_work_blocking("retry-me", b"{}")
    except RuntimeError:
        pass

    ran = []
    monkeypatch.setattr(main, "_run_tts_task", lambda task_id, body: ran.append(task_id))
    main._hard_tts_work_blocking("retry-me", b"{}")

    assert ran == ["retry-me"]


def test_different_task_ids_run_concurrently(isolated_main, monkeypatch):
    main = isolated_main
    ran = []
    lock = threading.Lock()

    def work(task_id, raw_body):
        with lock:
            ran.append(task_id)

    monkeypatch.setattr(main, "_run_tts_task", work)

    threads = [
        threading.Thread(target=main._hard_tts_work_blocking, args=(f"t{index}", b"{}"))
        for index in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(ran) == ["t0", "t1", "t2"]


def test_failure_with_queued_rerun_releases_the_slot(isolated_main, monkeypatch):
    # 回归（假绿教训）：上一版「有重跑排队时抛异常」只会 pop 重跑、不释放占位，
    # 该 task_id 之后永远被判为 ALREADY_RUNNING，再也没有人执行。
    main = isolated_main
    gate = threading.Event()
    attempts = []

    def boom_after_queue(task_id, raw_body):
        attempts.append(raw_body)
        if len(attempts) == 1:
            gate.wait(timeout=3)   # 让后到者有时间排队
            raise RuntimeError("生成失败")
        return

    monkeypatch.setattr(main, "_run_tts_task", boom_after_queue)

    raised = []

    def run_first():
        try:
            main._hard_tts_work_blocking("hazard", b'{"v":1}')
        except RuntimeError as error:
            raised.append(error)

    first = threading.Thread(target=run_first)
    first.start()
    time.sleep(0.1)
    main._hard_tts_work_blocking("hazard", b'{"v":2}')   # 排队待重跑
    gate.set()
    first.join(timeout=5)

    assert raised, "第一轮应当抛出"
    assert "hazard" not in main._running_task_ids
    assert "hazard" not in main._pending_rerun

    # 关键断言：之后再提交必须真的执行，而不是被当成「已在跑」
    main._hard_tts_work_blocking("hazard", b'{"v":3}')
    assert attempts[-1] == b'{"v":3}'


def test_rerun_rounds_are_capped(isolated_main, monkeypatch):
    # 怕的是：调用方疯狂重复提交同一 task_id，执行体被无限重跑，长期占住线程与编码信号量。
    main = isolated_main
    rounds = []

    def always_resubmit(task_id, raw_body):
        rounds.append(raw_body)
        # 每一轮执行期间都再提交一次：模拟调用方持续重试
        main._hard_tts_work_blocking(task_id, f'{{"v":{len(rounds)}}}'.encode())

    monkeypatch.setattr(main, "_run_tts_task", always_resubmit)

    main._hard_tts_work_blocking("spam", b'{"v":0}')

    assert len(rounds) == main.MAX_RERUN_ROUNDS
    assert "spam" not in main._running_task_ids
    assert "spam" not in main._pending_rerun


def test_resubmit_through_executor_never_writes_empty_success(isolated_main, monkeypatch):
    """同一 task_id 运行中经真实执行器再次提交：接力续跑，终态只写有效产物路径。

    怕的是：后到执行体拿到 ALREADY_RUNNING -> None，被旧代码变成空串后写
    finish(task_id, "")，把正在跑/排队的任务覆盖成 status=success 且 result 为空。
    """
    main = isolated_main
    task_id = "dup-exec"
    first_started = threading.Event()
    release_first = threading.Event()
    late_observed = threading.Event()
    seen = []
    finish_results = []
    blocking_returns = []

    original_begin_task = main._begin_task

    def observing_begin_task(tid, raw_body):
        outcome = original_begin_task(tid, raw_body)
        if outcome == main.ALREADY_RUNNING:
            late_observed.set()
        return outcome

    original_finish = main._TASKS.finish

    def recording_finish(tid, result):
        finish_results.append((tid, result))
        original_finish(tid, result)

    original_blocking = main._hard_tts_work_blocking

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

    monkeypatch.setattr(main, "_begin_task", observing_begin_task)
    monkeypatch.setattr(main._TASKS, "finish", recording_finish)
    monkeypatch.setattr(main, "_hard_tts_work_blocking", recording_blocking)
    monkeypatch.setattr(main, "_run_tts_task", fake_run)

    async def scenario():
        loop = asyncio.get_running_loop()
        await main._TASKS_EXECUTOR.submit(task_id, b'{"v":1}')
        assert await loop.run_in_executor(None, first_started.wait, 3)
        await main._TASKS_EXECUTOR.submit(task_id, b'{"v":2}')
        assert await loop.run_in_executor(None, late_observed.wait, 3)
        release_first.set()
        await asyncio.wait_for(main._TASKS_EXECUTOR.drain(), timeout=5)

    asyncio.run(scenario())

    record = main._query_task(task_id)
    assert seen == [b'{"v":1}', b'{"v":2}']
    assert finish_results == [(task_id, f"/download/{task_id}.opus")]
    assert all(result != "" for _, result in finish_results)
    assert record["status"] == "success"
    assert record["result"].endswith(".opus")
    assert (b'{"v":2}', None) in blocking_returns
    assert (b'{"v":1}', f"/download/{task_id}.opus") in blocking_returns
    assert task_id not in main._running_task_ids
    assert task_id not in main._pending_rerun


def test_failed_task_through_executor_releases_slot_for_resubmit(isolated_main, monkeypatch):
    """先到者异常：执行器写 failed、占位释放，后续同 task_id 提交能正常完成。"""
    main = isolated_main
    task_id = "fail-exec"
    attempts = []

    def flaky(tid, raw_body):
        attempts.append(raw_body)
        if raw_body == b'{"v":1}':
            raise RuntimeError("上游 500")
        return f"/download/{tid}.opus"

    monkeypatch.setattr(main, "_run_tts_task", flaky)

    async def scenario():
        await main._TASKS_EXECUTOR.submit(task_id, b'{"v":1}')
        failed = await asyncio.wait_for(
            main._TASKS_EXECUTOR.wait(task_id), timeout=5
        )
        assert failed.status == "failed"
        assert "上游 500" in failed.error
        assert task_id not in main._running_task_ids
        assert task_id not in main._pending_rerun
        await main._TASKS_EXECUTOR.submit(task_id, b'{"v":2}')
        return await asyncio.wait_for(
            main._TASKS_EXECUTOR.wait(task_id), timeout=5
        )

    succeeded = asyncio.run(scenario())

    assert attempts == [b'{"v":1}', b'{"v":2}']
    assert succeeded.status == "success"
    assert succeeded.result == f"/download/{task_id}.opus"
    assert task_id not in main._running_task_ids
    assert task_id not in main._pending_rerun
