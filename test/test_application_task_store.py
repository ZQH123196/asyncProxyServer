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


def test_application_layer_modules_carry_no_network_symbols():
    """应用层不认识 HTTP 也不认识 WS。两份实现逐字相同，只比对一份即可。"""
    root = Path(task_store.__file__).resolve().parent
    forbidden = ("fastapi", "starlette", "Request", "UploadFile", "WebSocket", "uvicorn")
    offenders = {
        name: [symbol for symbol in forbidden if symbol in (root / name).read_text(encoding="utf-8")]
        for name in ("task_store.py", "executor.py")
    }

    assert offenders == {"task_store.py": [], "executor.py": []}
