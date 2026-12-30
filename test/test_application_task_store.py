"""应用层任务表：提交后待执行、查询取状态与结果、失败写原因、重复提交重置。

怕的是：有人把任务状态散回各处分支，或者失败只打日志而 error 永远为空，
导致调用方查到的「失败」没有任何原因可用。
"""

from pathlib import Path

import task_store


def _record(task_id, status, result=None, error=None, error_code=None):
    """任务记录的对外形状。类型与原因分两个字段，不靠 error 文本承载类型。"""
    return {
        "task_id": task_id,
        "status": status,
        "result": result,
        "error": error,
        "error_code": error_code,
    }


def test_submitted_task_is_pending():
    store = task_store.TaskStore()

    store.submit("t1", payload={"input": "你好"})

    assert store.query("t1").as_mapping() == _record("t1", "pending")


def test_query_returns_status_and_result_after_completion():
    store = task_store.TaskStore()
    store.submit("t1", payload={"input": "你好"})

    store.finish("t1", result="opus:t1.opus")

    assert store.query("t1").as_mapping() == _record("t1", "success", "opus:t1.opus")


def test_failed_task_carries_the_reason():
    store = task_store.TaskStore()
    store.submit("t1", payload={"input": "你好"})

    store.fail("t1", "上游 500")

    assert store.query("t1").as_mapping() == _record("t1", "failed", error="上游 500")


def test_resubmit_resets_a_finished_task_to_pending():
    store = task_store.TaskStore()
    store.submit("t1", payload={"input": "旧"})
    store.finish("t1", result="opus:old.opus")

    store.submit("t1", payload={"input": "新"})

    assert store.query("t1").as_mapping() == _record("t1", "pending")


def test_terminal_records_evict_after_ttl_but_active_tasks_stay():
    now = [100.0]
    store = task_store.TaskStore(terminal_ttl_seconds=10.0, clock=lambda: now[0])
    store.submit("old-success", "payload")
    store.finish("old-success", result="done")
    store.submit("old-failed", "payload")
    store.fail("old-failed", "boom")
    store.submit("active-pending", "payload")
    store.submit("active-running", "payload")
    store.mark_running("active-running")

    now[0] += 11.0

    assert store.query("old-success").result == task_store.TASK_NOT_FOUND_RESULT
    assert store.query("old-failed").result == task_store.TASK_NOT_FOUND_RESULT
    assert store.query("active-pending").status == task_store.PENDING
    assert store.query("active-running").status == task_store.RUNNING
    assert store.active_task_ids() == {"active-pending", "active-running"}


def test_terminal_capacity_evicts_oldest_terminal_records_only():
    now = [0.0]
    store = task_store.TaskStore(
        terminal_ttl_seconds=1000.0,
        max_terminal_records=2,
        clock=lambda: now[0],
    )
    for index in range(4):
        store.submit(f"done-{index}", "payload")
        store.finish(f"done-{index}", result=f"r{index}")
        now[0] += 1.0
    store.submit("still-pending", "payload")
    store.submit("still-running", "payload")
    store.mark_running("still-running")

    assert store.query("done-0").result == task_store.TASK_NOT_FOUND_RESULT
    assert store.query("done-1").result == task_store.TASK_NOT_FOUND_RESULT
    assert store.query("done-2").result == "r2"
    assert store.query("done-3").result == "r3"
    assert store.query("still-pending").status == task_store.PENDING
    assert store.query("still-running").status == task_store.RUNNING


def test_stale_generation_writes_are_ignored_by_cas():
    store = task_store.TaskStore()
    first_generation = store.submit("t1", "old")
    second_generation = store.submit("t1", "new")

    assert second_generation > first_generation
    assert store.mark_running("t1", generation=first_generation) is None
    assert store.finish("t1", result="old-result", generation=first_generation) is False
    assert store.fail("t1", "old-error", generation=first_generation) is False
    assert store.query("t1").as_mapping() == _record("t1", "pending")

    assert store.mark_running("t1", generation=second_generation) is not None
    assert store.finish("t1", result="new-result", generation=second_generation) is True
    assert store.fail("t1", "late-error", generation=first_generation) is False
    assert store.query("t1").as_mapping() == _record("t1", "success", "new-result")


def test_application_layer_modules_carry_no_network_symbols():
    """应用层不认识 HTTP 也不认识 WS。两份实现逐字相同，只比对一份即可。"""
    root = Path(task_store.__file__).resolve().parent
    forbidden = ("fastapi", "starlette", "Request", "UploadFile", "WebSocket", "uvicorn")
    offenders = {
        name: [symbol for symbol in forbidden if symbol in (root / name).read_text(encoding="utf-8")]
        for name in ("task_store.py", "executor.py")
    }

    assert offenders == {"task_store.py": [], "executor.py": []}
