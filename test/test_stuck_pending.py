"""回归：执行中又被提交时，那次提交不能被丢弃。

原缺陷：后到者被直接跳过，但提交接口已把任务重置成 pending，
先到者收尾写的是自己的终态 —— 后到者那次提交无人服务，查询永远是 pending。
"""

import threading
import time


def test_resubmit_while_running_does_not_leave_task_pending(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    gate = threading.Event()
    rounds = []

    def work(task_id, raw_body):
        rounds.append(raw_body)
        if len(rounds) == 1:
            gate.wait(timeout=3)
        runtime.tasks.finish(task_id, "done")

    monkeypatch.setattr(runtime.tts_pipeline, "execute", work)
    runtime.tasks.submit("dup", payload=b'{"v":0}')

    first = threading.Thread(target=runtime.mutex_runner.run_blocking, args=("dup", b'{"v":1}'))
    first.start()
    time.sleep(0.1)
    # 模拟第二次提交：接口把任务重置为 pending，并派发第二个执行体
    runtime.tasks.submit("dup", payload=b'{"v":2}')
    runtime.mutex_runner.run_blocking("dup", b'{"v":2}')
    gate.set()
    first.join(timeout=5)

    assert runtime.query_task("dup")["status"] == "success"
    assert len(rounds) == 2
