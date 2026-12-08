"""任务状态存进程内字典：重启即丢，提交幂等，查询与批量查询形状不变。

怕的是：有人把持久化塞回来（重启后按旧请求体重派），
或者提交不再是幂等的（同任务号二次提交留下旧结果）。

任务表的实现在应用层 task_store.py，本文件经 main 的查询入口验对外形状。
"""

import threading


def _submit(main, task_id):
    main._TASKS.submit(task_id, payload=b"{}")


def test_submit_returns_task_that_is_pending(isolated_main):
    main = isolated_main

    _submit(main, "t1")

    assert main._query_task("t1") == {"task_id": "t1", "status": "pending", "result": None, "error": None, "error_code": None}


def test_resubmit_resets_previous_result_to_pending(isolated_main):
    # 同任务号重复提交仍是幂等语义：旧结果被清掉，重新回到待执行。
    main = isolated_main
    _submit(main, "t1")
    main._TASKS.finish("t1", "/download/t1.opus")

    _submit(main, "t1")

    assert main._query_task("t1") == {"task_id": "t1", "status": "pending", "result": None, "error": None, "error_code": None}


def test_unknown_task_id_is_reported_as_failed_not_found(isolated_main):
    # 进程重启后字典为空，查任何任务号都必须是「未知任务」，不能返回旧数据。
    main = isolated_main

    assert main._query_task("never-submitted") == {
        "task_id": "never-submitted",
        "status": "failed",
        "result": "Task not found",
        "error": None,
        "error_code": None,
    }


def test_batch_query_keeps_requested_order_and_marks_unknown(isolated_main):
    main = isolated_main
    _submit(main, "a")
    _submit(main, "b")
    main._TASKS.finish("b", "/download/b.opus")

    results = main._query_tasks(["b", "missing", "a"])

    assert [item["task_id"] for item in results] == ["b", "missing", "a"]
    assert results[0] == {
        "task_id": "b",
        "status": "success",
        "result": "/download/b.opus",
        "error": None,
        "error_code": None,
    }
    assert results[1]["result"] == "Task not found"
    assert results[2]["status"] == "pending"


def test_concurrent_submits_and_updates_do_not_lose_writes(isolated_main):
    # 线程池里多个线程同时读写；丢写会让任务卡在 pending 或漏掉终态。
    main = isolated_main
    task_ids = [f"c{index}" for index in range(64)]

    def submit_then_finish(task_id):
        _submit(main, task_id)
        main._TASKS.finish(task_id, f"/download/{task_id}.opus")

    threads = [threading.Thread(target=submit_then_finish, args=(tid,)) for tid in task_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    results = main._query_tasks(task_ids)
    assert [item["status"] for item in results] == ["success"] * len(task_ids)


def test_status_update_ignores_task_that_was_never_submitted(isolated_main):
    # 执行体收尾写终态时任务可能已经被清理掉；不能因此凭空造出一条记录。
    main = isolated_main

    main._TASKS.finish("ghost", "/download/ghost.opus")

    assert main._query_task("ghost")["result"] == "Task not found"
