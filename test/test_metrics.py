"""可观测指标：/metrics 端点、真实数据源计数与采集异常隔离。

怕的是：指标暴露依赖外部库或真实上游、任务主流程被指标异常拖垮、
业务指标与任务表/产物目录/质检事件脱节。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import quote

import pytest
import yaml

from metrics import PROMETHEUS_CONTENT_TYPE, ProxyMetrics
from tts_quality import TtsQualityError

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _asgi_request(app, method: str, path: str, *, body: bytes = b""):
    """不依赖 httpx 的最小 ASGI 调用器。"""

    async def scenario():
        headers = [(b"content-type", b"application/json")]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": quote(path).encode("latin-1"),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = None
        response_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_headers.extend(message.get("headers", []))
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await app(scope, receive, send)
        header_map = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_headers
        }
        return status_code, header_map, b"".join(chunks)

    return asyncio.run(scenario())


def _metric_value(body: bytes, sample_key: str) -> float:
    for line in body.decode("utf-8").splitlines():
        if line.startswith("#"):
            continue
        parts = line.rsplit(" ", 1)
        if len(parts) == 2 and parts[0] == sample_key:
            return float(parts[1])
    raise AssertionError(f"未找到指标样本 {sample_key!r}：\n{body.decode('utf-8')}")


class _FakeTaskStore:
    def __init__(self, active_ids):
        self._active_ids = set(active_ids)

    def active_task_ids(self):
        return set(self._active_ids)


class _FakeArtifactStore:
    def __init__(self, value):
        self._value = value

    def artifact_disk_bytes(self):
        return self._value


def test_metrics_endpoint_exposes_required_metrics_without_external_deps(isolated_runtime):
    response = isolated_runtime.app.state.metrics_endpoint()

    assert response.status_code == 200
    assert response.headers["content-type"] == PROMETHEUS_CONTENT_TYPE
    body = response.body
    for name in (
        "process_resident_memory_bytes",
        "process_uptime_seconds",
        "service_requests_total",
        "async_proxy_tasks_inflight",
        "async_proxy_tasks_total",
        "async_proxy_quality_check_failed_total",
        "async_proxy_artifact_disk_bytes",
    ):
        assert f"# HELP {name} " in body.decode("utf-8")
        assert f"# TYPE {name} " in body.decode("utf-8")
    assert _metric_value(body, "process_resident_memory_bytes") >= 0
    assert _metric_value(body, "process_uptime_seconds") >= 0
    assert _metric_value(body, "async_proxy_tasks_inflight") == 0
    assert _metric_value(body, 'async_proxy_tasks_total{status="success"}') == 0
    assert _metric_value(body, 'async_proxy_tasks_total{status="failed"}') == 0
    assert _metric_value(body, "async_proxy_quality_check_failed_total") == 0
    assert _metric_value(body, "async_proxy_artifact_disk_bytes") == 0
    assert 'op="metrics"' not in body.decode("utf-8")


def test_metrics_count_http_and_ws_requests_by_operation(isolated_runtime):
    runtime = isolated_runtime.runtime
    app = isolated_runtime.app

    status, _headers, _body = _asgi_request(
        app, "GET", "/v1/audio/async/status/unknown"
    )
    assert status == 200
    status, _headers, _body = _asgi_request(app, "GET", "/download/missing.opus")
    assert status == 404
    asyncio.run(runtime.ws_operations["ping"]("req-1", {}, None))

    response_body = app.state.metrics_endpoint().body
    assert _metric_value(
        response_body, 'service_requests_total{op="status",status="success"}'
    ) == 1
    assert _metric_value(
        response_body, 'service_requests_total{op="download",status="error"}'
    ) == 1
    assert _metric_value(
        response_body, 'service_requests_total{op="ping",status="success"}'
    ) == 1


def test_metrics_track_task_inflight_and_terminal_totals(isolated_runtime):
    runtime = isolated_runtime.runtime
    tasks = runtime.tasks
    tasks.submit("t-pending", b"{}")
    tasks.submit("t-running", b"{}")
    tasks.mark_running("t-running")

    body = isolated_runtime.app.state.metrics_endpoint().body
    assert _metric_value(body, "async_proxy_tasks_inflight") == 2
    assert _metric_value(body, 'async_proxy_tasks_total{status="success"}') == 0
    assert _metric_value(body, 'async_proxy_tasks_total{status="failed"}') == 0

    tasks.finish("t-pending", "/download/t-pending.opus")
    tasks.fail("t-running", "boom")

    body = isolated_runtime.app.state.metrics_endpoint().body
    assert _metric_value(body, "async_proxy_tasks_inflight") == 0
    assert _metric_value(body, 'async_proxy_tasks_total{status="success"}') == 1
    assert _metric_value(body, 'async_proxy_tasks_total{status="failed"}') == 1


def test_metrics_sum_only_artifact_extensions_in_audio_dir(isolated_runtime):
    audio_dir = isolated_runtime.runtime.artifact_store.audio_dir
    (audio_dir / "a.opus").write_bytes(b"x" * 10)
    (audio_dir / "b.txt").write_bytes(b"x" * 5)
    (audio_dir / "c.wav").write_bytes(b"x" * 7)
    (audio_dir / "ignored.bin").write_bytes(b"x" * 100)

    body = isolated_runtime.app.state.metrics_endpoint().body

    assert _metric_value(body, "async_proxy_artifact_disk_bytes") == 22


def test_metrics_count_quality_check_failures_from_pipeline(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    pipeline = runtime.tts_pipeline
    monkeypatch.setattr(pipeline._backend, "generate", lambda raw_body: b"audio")
    monkeypatch.setattr(pipeline._backend, "max_attempts", 2)

    monkeypatch.setattr(
        pipeline,
        "_assess_wav",
        lambda wav_path, text, ceiling_sec=None: {
            "passed": False,
            "diag": "拉伸",
            "reason": "stretch",
        },
    )
    with pytest.raises(TtsQualityError):
        pipeline.execute("t-quality-failed", b'{"input": "hi"}')

    body = isolated_runtime.app.state.metrics_endpoint().body
    assert _metric_value(body, "async_proxy_quality_check_failed_total") == 2

    monkeypatch.setattr(pipeline._backend, "max_attempts", 1)

    def raising_assess(wav_path, text, ceiling_sec=None):
        raise ValueError("bad wav")

    monkeypatch.setattr(pipeline, "_assess_wav", raising_assess)
    with pytest.raises(RuntimeError):
        pipeline.execute("t-quality-error", b'{"input": "hi"}')

    body = isolated_runtime.app.state.metrics_endpoint().body
    assert _metric_value(body, "async_proxy_quality_check_failed_total") == 3


def test_metrics_render_escapes_labels_and_formats_with_fake_clock():
    metrics = ProxyMetrics(
        clock=lambda: 112.5,
        start_time=100.0,
        rss_reader=lambda: 2048.0,
    )
    metrics.record_request('op"x', "success")
    metrics.record_task_terminal("success")

    body = metrics.render(
        tasks=_FakeTaskStore({"a", "b"}),
        artifact_store=_FakeArtifactStore(99),
    ).encode("utf-8")

    assert _metric_value(body, "process_resident_memory_bytes") == 2048
    assert _metric_value(body, "process_uptime_seconds") == 12.5
    assert _metric_value(body, "async_proxy_tasks_inflight") == 2
    assert _metric_value(body, 'async_proxy_tasks_total{status="success"}') == 1
    assert _metric_value(body, "async_proxy_artifact_disk_bytes") == 99
    assert _metric_value(
        body, 'service_requests_total{op="op\\"x",status="success"}'
    ) == 1


def test_task_terminal_succeeds_when_metrics_callback_raises(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime

    def raising_callback(status):
        raise RuntimeError("metrics down")

    monkeypatch.setattr(runtime.tasks, "_on_terminal", raising_callback)
    runtime.tasks.submit("t-ok", b"{}")

    assert runtime.tasks.finish("t-ok", "/download/t-ok.opus") is True
    assert runtime.query_task("t-ok")["status"] == "success"


def test_metrics_endpoint_omits_failing_collector_without_error(isolated_runtime, monkeypatch):
    runtime = isolated_runtime.runtime
    monkeypatch.setattr(
        runtime.artifact_store,
        "artifact_disk_bytes",
        lambda: (_ for _ in ()).throw(RuntimeError("scan failed")),
    )

    response = isolated_runtime.app.state.metrics_endpoint()

    assert response.status_code == 200
    body = response.body.decode("utf-8")
    assert "async_proxy_artifact_disk_bytes" not in body
    assert "async_proxy_tasks_inflight" in body


def test_observability_manifest_declares_scrape_logs_metrics_and_alerts():
    manifest = yaml.safe_load(
        (_PROJECT_ROOT / "observability.yaml").read_text(encoding="utf-8")
    )

    assert manifest["schemaVersion"] == 1
    assert manifest["project"] == "asyncProxyServer"
    assert manifest["ownerBot"] == "trans_app 负责人"
    assert manifest["scrape"][0]["url"].endswith("/metrics")
    assert manifest["scrape"][0]["optional"] is True
    assert any("asyncProxyServer-out.log" in entry["path"] for entry in manifest["logs"])
    metric_names = {entry["name"] for entry in manifest["keyMetrics"]}
    assert {
        "async_proxy_tasks_inflight",
        "async_proxy_tasks_total",
        "async_proxy_quality_check_failed_total",
        "async_proxy_artifact_disk_bytes",
    } <= metric_names
    alert_ids = [entry["id"] for entry in manifest["alerts"]]
    assert alert_ids and len(alert_ids) == len(set(alert_ids))
    assert all(entry["severity"] in ("warning", "critical") for entry in manifest["alerts"])


def _load_alerts() -> tuple[dict, dict[str, dict]]:
    manifest = yaml.safe_load(
        (_PROJECT_ROOT / "observability.yaml").read_text(encoding="utf-8")
    )
    return manifest, {entry["id"]: entry for entry in manifest["alerts"]}


def test_observability_memory_alert_filters_project_label_and_uses_8gib_threshold():
    manifest, alerts = _load_alerts()

    project = manifest["project"]
    alert = alerts["async_proxy_memory_high"]
    expr = alert["expr"]
    assert f'process_resident_memory_bytes{{project="{project}"}}' in expr
    assert "8 * 1024 * 1024 * 1024" in expr
    assert "2 * 1024 * 1024 * 1024" not in expr
    assert "8 GiB" in alert["summary"]
    assert alert["severity"] == "warning"
    assert alert["for"]


def test_observability_service_error_alert_filters_project_on_all_selectors():
    import re

    manifest, alerts = _load_alerts()

    project = manifest["project"]
    expr = alerts["async_proxy_service_error_rate_high"]["expr"]
    selector_labels = re.findall(r"service_requests_total\{([^}]*)\}", expr)
    assert len(selector_labels) == 2
    assert expr.count("service_requests_total") == len(selector_labels)
    assert all(f'project="{project}"' in labels for labels in selector_labels)
    assert any('status="error"' in labels for labels in selector_labels)
    assert "[10m]" in expr
    assert "> 0.05" in expr


def test_observability_quality_alert_requires_failure_rate_and_minimum_tasks():
    manifest, alerts = _load_alerts()

    project = manifest["project"]
    alert = alerts["async_proxy_quality_check_failures"]
    expr = alert["expr"]
    assert "async_proxy_quality_check_failed_total" in expr
    assert "async_proxy_tasks_total" in expr
    assert expr.count("[10m]") == 3
    assert "> 0.05" in expr
    assert ">= 100" in expr
    assert " and " in expr
    assert ">= 5" not in expr
    # async_proxy_* 是本服务专属指标，无需 project 过滤；确保没有被误加错标签。
    assert f'project="{project}"' not in expr
    assert alert["severity"] in ("warning", "critical")
    assert alert["for"]
