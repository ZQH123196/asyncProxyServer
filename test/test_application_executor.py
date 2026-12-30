"""应用层执行器：提交立刻返回待执行，任务体在后台执行，查询取状态与结果。

怕的是：提交原地等执行体跑完（同步形态回流），或者执行体抛错时任务永远停在
执行中、error 永远为空，调用方只能靠日志猜原因。
"""

import asyncio
import threading
import time

import executor
import task_store


def _run(coroutine):
    return asyncio.run(coroutine)


def _wait_for(store, task_id, status, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = store.query(task_id)
        if record.status == status:
            return record
        time.sleep(0.01)
    raise AssertionError(f"{task_id} 未在 {timeout} 秒内到达 {status}，实际 {store.query(task_id)}")


def test_submit_returns_pending_before_the_task_runs():
    """提交立刻返回待执行：任务体放行之前，提交已经返回。"""
    store = task_store.TaskStore()
    gate = threading.Event()

    async def blocked(task_id, payload):
        gate.wait(timeout=3)
        return "unused"

    runner = executor.Executor(store, blocked)
    body = {"input": "你好"}

    async def scenario():
        returned = await runner.submit("t1", body)
        gate.set()
        await runner.drain()
        return returned

    returned = _run(scenario())

    assert returned.as_mapping() == {"task_id": "t1", "status": "pending", "result": None, "error": None, "error_code": None}


def test_query_reports_success_with_the_runner_result():
    store = task_store.TaskStore()

    async def succeed(task_id, payload):
        return "opus:" + task_id

    runner = executor.Executor(store, succeed)
    _run(runner.submit("t1", {"input": "你好"}))

    _run(runner.drain())

    assert store.query("t1").as_mapping()["status"] == "success"
    assert store.query("t1").result == "opus:t1"


def test_failed_runner_puts_the_reason_into_error():
    store = task_store.TaskStore()

    async def boom(task_id, payload):
        raise RuntimeError("上游 500")

    runner = executor.Executor(store, boom)
    _run(runner.submit("t1", {"input": "你好"}))

    _run(runner.drain())

    assert store.query("t1").status == task_store.FAILED
    assert "上游 500" in store.query("t1").error


def test_failed_tts_task_reports_the_reason_without_raising(isolated_runtime, monkeypatch):
    """走真实执行体：上游失败时任务写 failed，原因落进 error，不把异常抛给派发方。"""
    runtime = isolated_runtime.runtime

    def upstream_down(*args, **kwargs):
        raise RuntimeError("上游 502")

    monkeypatch.setattr(runtime.tts_pipeline._backend.http, "post", upstream_down)
    body = b'{"input": "\xe4\xbd\xa0\xe5\xa5\xbd"}'

    async def scenario():
        await runtime.executor.submit("t-fail", body)
        return await runtime.executor.wait("t-fail")

    record = _run(scenario())

    assert record.status == "failed"
    assert "上游 502" in record.error


def test_submit_endpoint_is_a_thin_shell(isolated_runtime, monkeypatch):
    """端点只解请求、调应用层、编响应：返回体取自应用层的记录。

    任务体换成假实现：本用例只验端点形状，不碰上游。
    """
    isolated = isolated_runtime
    runtime = isolated.runtime
    seen = []

    async def fake(task_id, payload):
        seen.append((task_id, payload))
        return "unused"

    monkeypatch.setattr(runtime, "executor", executor.Executor(runtime.tasks, fake))

    class _FakeRequest:
        async def body(self):
            return b'{"input": "\xe4\xbd\xa0\xe5\xa5\xbd"}'

    async def scenario():
        response = await isolated.app.state.proxy_start_tts(_FakeRequest(), "shell-task")
        await runtime.executor.drain()
        return response

    response = _run(scenario())

    assert response == {"task_id": "shell-task", "status": "pending"}
    assert seen == [("shell-task", b'{"input": "\xe4\xbd\xa0\xe5\xa5\xbd"}')]


def test_runner_returning_none_leaves_the_record_untouched():
    """任务体返回 None 表示未取得所有权：不写终态，也不把待执行改成成功。"""
    store = task_store.TaskStore()

    async def decline(task_id, payload):
        return None

    runner = executor.Executor(store, decline)

    async def scenario():
        await runner.submit("t1", {"input": "你好"})
        await runner.drain()

    _run(scenario())

    record = store.query("t1")
    assert record.status == task_store.PENDING
    assert record.result is None


def test_failed_previous_generation_relays_to_newer_queued_payload():
    """前轮失败时已有更新 generation 排队：旧失败不吞新提交，继续执行最新载荷。"""
    store = task_store.TaskStore()
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []
    statuses = []

    async def run(task_id, payload):
        seen.append(payload)
        statuses.append(store.query(task_id).status)
        if payload == b"first":
            started.set()
            await release.wait()
            raise RuntimeError("first attempt failed")
        return "ok:" + payload.decode()

    runner = executor.Executor(store, run)

    async def scenario():
        await runner.submit("t1", b"first")
        await started.wait()
        await runner.submit("t1", b"second")
        assert store.query("t1").status == task_store.PENDING
        release.set()
        await asyncio.wait_for(runner.drain(), timeout=3)
        return store.query("t1")

    record = _run(scenario())

    assert seen == [b"first", b"second"]
    assert statuses == [task_store.RUNNING, task_store.RUNNING]
    assert record.status == task_store.SUCCESS
    assert record.result == "ok:second"
    assert record.error is None


def test_newer_submission_supersedes_older_result_without_overwriting_it():
    """旧 generation 完成时已有新提交：旧结果被 CAS 忽略，接力执行新载荷。"""
    store = task_store.TaskStore()
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def run(task_id, payload):
        seen.append(payload)
        if payload == b"first":
            started.set()
            await release.wait()
        return "ok:" + payload.decode()

    runner = executor.Executor(store, run)

    async def scenario():
        await runner.submit("t1", b"first")
        await started.wait()
        await runner.submit("t1", b"second")
        release.set()
        await asyncio.wait_for(runner.drain(), timeout=3)
        return store.query("t1")

    record = _run(scenario())

    assert seen == [b"first", b"second"]
    assert record.status == task_store.SUCCESS
    assert record.result == "ok:second"


def test_old_runner_completion_callback_does_not_clear_new_runner_marker():
    """旧执行体收尾回调与新 submit 交错：不得出现幽灵 runner 或双 _run 并发。

    安排 v2 提交落在 v1 任务已结束、但 v1 done callback 尚未执行的窗口内，
    再等一个调度轮回后提交 v3。旧实现会因无条件清理活跃标记而派发幽灵 runner，
    导致 v2 与 v3 的 _run 并发；修复后按 runner 身份清理，始终只有单执行体。
    """
    store = task_store.TaskStore()
    release_v1 = asyncio.Event()
    gate_v2 = asyncio.Event()
    v1_started = asyncio.Event()
    v2_started = asyncio.Event()
    seen = []
    active = 0
    max_active = 0

    async def run(task_id, payload):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        seen.append(payload)
        try:
            if payload == b"v1":
                v1_started.set()
                await release_v1.wait()
            elif payload == b"v2":
                v2_started.set()
                await gate_v2.wait()
            return "ok:" + payload.decode()
        finally:
            active -= 1

    runner = executor.Executor(store, run)

    async def scenario():
        await runner.submit("t1", b"v1")
        await v1_started.wait()

        async def submit_v2_in_gap():
            await release_v1.wait()
            await runner.submit("t1", b"v2")

        submit_task = asyncio.create_task(submit_v2_in_gap())
        await asyncio.sleep(0)
        release_v1.set()
        await asyncio.wait_for(v2_started.wait(), timeout=3)
        await asyncio.sleep(0)
        await runner.submit("t1", b"v3")
        gate_v2.set()
        await asyncio.wait_for(runner.drain(), timeout=3)
        await submit_task
        return store.query("t1")

    record = _run(scenario())

    assert max_active == 1
    assert seen == [b"v1", b"v2", b"v3"]
    assert record.status == task_store.SUCCESS
    assert record.result == "ok:v3"


def test_declining_runner_does_not_overwrite_an_existing_terminal_result():
    """迟到的执行体即使返回 None，也不能把已写好的成功终态改回执行中或空结果。"""
    store = task_store.TaskStore()

    async def decline(task_id, payload):
        return None

    runner = executor.Executor(store, decline)

    async def scenario():
        store.submit("t1", "payload")
        store.finish("t1", "/download/kept.opus")
        await runner._execute("t1")

    _run(scenario())

    record = store.query("t1")
    assert record.status == task_store.SUCCESS
    assert record.result == "/download/kept.opus"
