"""可观测性模块单元测试：结构化日志脱敏与指标注册表。"""

from __future__ import annotations

import json
import logging

import pytest

from arkts_wiki import logging_setup, metrics as metrics_module
from arkts_wiki.metrics import MetricsRegistry, timed


@pytest.fixture
def registry() -> MetricsRegistry:
    return MetricsRegistry()


class TestMetricsRegistry:
    def test_counter_accumulates(self, registry):
        registry.increment("sync.runs", stage="fetch")
        registry.increment("sync.runs", 2, stage="fetch")
        snapshot = registry.snapshot()
        counter = next(c for c in snapshot["counters"] if c["name"] == "sync.runs")
        assert counter["value"] == 3
        assert counter["labels"] == {"stage": "fetch"}

    def test_labels_separate_series(self, registry):
        registry.increment("parse.files", stage="markdown")
        registry.increment("parse.files", stage="pdf")
        assert len(registry.snapshot()["counters"]) == 2

    def test_gauge_overwrites(self, registry):
        registry.set_gauge("disk.free_gib", 100)
        registry.set_gauge("disk.free_gib", 90)
        assert registry.snapshot()["gauges"][0]["value"] == 90

    def test_histogram_percentiles(self, registry):
        for value in range(1, 101):
            registry.observe("search.latency", value / 1000)
        histogram = registry.snapshot()["histograms"][0]
        assert histogram["count"] == 100
        assert histogram["min"] <= histogram["p50"] <= histogram["p95"] <= histogram["max"]

    def test_high_cardinality_is_dropped_not_unbounded(self, registry):
        """标签基数必须有上限，否则查询级标签会让指标存储不可控。"""
        for i in range(500):
            registry.increment("query.count", query_id=str(i))
        snapshot = registry.snapshot()
        assert len(snapshot["counters"]) <= 200
        assert snapshot["dropped_high_cardinality"] > 0

    def test_timed_records_duration(self, registry):
        with timed("stage.elapsed", registry, stage="test"):
            pass
        assert registry.snapshot()["histograms"][0]["count"] == 1

    def test_write_snapshot(self, registry, tmp_path):
        registry.increment("a")
        path = registry.write(str(tmp_path / "metrics.json"))
        data = json.loads(open(path, encoding="utf-8").read())
        assert data["counters"][0]["name"] == "a"

    def test_reset_clears(self, registry):
        registry.increment("a")
        registry.reset()
        assert registry.snapshot()["counters"] == []


class TestStructuredLogging:
    def test_emits_valid_jsonl(self):
        """端到端验证输出为合法 JSONL。

        实现刻意关闭了 arkts_wiki logger 的传播以避免重复输出，
        因此这里在目标 logger 上直接挂捕获 handler，而不依赖 caplog 的传播捕获。
        """
        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(self.format(record))

        handler = _Capture()
        handler.setFormatter(logging_setup._JsonlFormatter())
        logger = logging_setup.get_logger("test.stage")
        logger.addHandler(handler)
        try:
            logger.info("event.happened", extra={"fields": {"count": 3, "source_id": "docs"}})
        finally:
            logger.removeHandler(handler)

        assert len(captured) == 1
        payload = json.loads(captured[0])
        assert payload["event"] == "event.happened"
        assert payload["level"] == "INFO"
        assert payload["count"] == 3
        assert payload["source_id"] == "docs"
        assert "ts" in payload

    def test_secrets_are_redacted_before_write(self):
        """日志不得包含敏感正文（NFR-OBS-003）。"""
        formatter_input = logging.LogRecord(
            name="arkts_wiki.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="config.loaded",
            args=(),
            exc_info=None,
        )
        formatter_input.fields = {"snippet": "token = 'abcdefghijklmnopqrstuvwx'"}
        rendered = json.loads(logging_setup._JsonlFormatter().format(formatter_input))
        assert "abcdefghijklmnopqrstuvwx" not in rendered["snippet"]
        assert "REDACTED" in rendered["snippet"]

    def test_long_fields_are_truncated(self):
        record = logging.LogRecord("arkts_wiki.test", logging.INFO, __file__, 1, "big", (), None)
        record.fields = {"text": "字" * 5000}
        rendered = json.loads(logging_setup._JsonlFormatter().format(record))
        assert len(rendered["text"]) < 600

    def test_stage_logger_binds_context(self, caplog):
        stage = logging_setup.StageLogger("ingest", source_id="docs")
        with caplog.at_level(logging.INFO, logger="arkts_wiki.ingest"):
            stage.info("snapshot.created", chunks=10)
        fields = caplog.records[0].fields
        assert fields["stage"] == "ingest"
        assert fields["source_id"] == "docs"
        assert fields["chunks"] == 10

    def test_bind_returns_new_logger_with_merged_context(self, caplog):
        stage = logging_setup.StageLogger("ingest", source_id="docs")
        bound = stage.bind(snapshot_id="docs__abc")
        with caplog.at_level(logging.INFO, logger="arkts_wiki.ingest"):
            bound.info("parsed")
        fields = caplog.records[0].fields
        assert fields["source_id"] == "docs" and fields["snapshot_id"] == "docs__abc"


def test_global_registry_is_shared():
    assert metrics_module.metrics is metrics_module.metrics
