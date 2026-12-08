"""任务状态不允许有持久化与重启恢复的入口。

怕的是：有人把 SQLite 任务表、请求体落盘或重启重派塞回来。
本项目只缓存可复用产物，不承担「可恢复的产物生产」。
"""

from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_main_imports_no_database_driver(isolated_main):
    assert not hasattr(isolated_main, "sqlite3")


def test_main_has_no_persistence_entrypoints(isolated_main):
    removed = (
        "_db",
        "_persist_request_body",
        "_load_request_body",
        "init_db",
        "_dispatch_resumed_tasks",
        "_REDISPATCH_QUEUE",
        "DB_FILE",
    )
    assert [name for name in removed if hasattr(isolated_main, name)] == []


def test_no_database_driver_imported_anywhere_in_service():
    offenders = [
        path.name
        for path in _PROJECT_ROOT.glob("*.py")
        if "import sqlite3" in path.read_text(encoding="utf-8")
    ]

    assert offenders == []
