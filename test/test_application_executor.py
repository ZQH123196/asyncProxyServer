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
