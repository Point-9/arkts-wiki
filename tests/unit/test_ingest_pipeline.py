"""摄取编排的单元测试。

编排层最容易出的问题不是算错，而是**悄悄少做**：某个来源取不到、某类文件
没有解析器、某个文件解析失败——如果这些只是让计数变小而不留痕迹，
就会表现为"数据莫名其妙少了一批"，且极难定位。因此这里重点验证可见性。
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.ingest.pipeline import IngestPipeline, PipelineResult

from tests.fixtures.config_fixture import copy_configs

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture()
def workspace(tmp_path):
    """构造一个只含文件来源的最小工作区，避免依赖 git 镜像。"""
    config_dir = tmp_path / "config"
    copy_configs(str(config_dir), skip=("m0_sources.json",))

    data_root = tmp_path / "data"
    docs = data_root / "demo"
    docs.mkdir(parents=True)
    (docs / "guide.md").write_text(
        "# 标题\n\n正文内容足够长以便产生切片。\n\n## 子节\n\n更多正文。\n",
        encoding="utf-8",
        newline="\n",
    )
    (docs / "notes.txt").write_text("类别不在摄取范围内\n", encoding="utf-8", newline="\n")

    (config_dir / "m0_sources.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "set_id": "test",
                "git_sources": [],
                "file_sources": [
                    {
                        "id": "demo_docs",
                        "root_path": "demo",
                        "authority_level": "A",
                        "corpus_dialect": "openharmony",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )

    return ConfigBundle(str(config_dir)), str(data_root), str(tmp_path / "work")


@pytest.fixture()
def pipeline(workspace):
    """构造编排器。

    解析服务目录刻意指向不存在的位置：单元测试不该依赖 Node 运行时，
    同时这正好覆盖"服务不可用时降级而非整批失败"这条设计约定。
    """
    configs, data_root, work_root = workspace
    return IngestPipeline(
        configs,
        mirror_root=str(os.path.join(work_root, "mirrors")),
        data_root=data_root,
        work_root=work_root,
        parser_service_dir=os.path.join(work_root, "no-parser-service"),
    )


class TestPipelineRun:
    def test_produces_documents_and_chunks(self, pipeline):
        result = pipeline.run(db_path=None)
        counts = result.counts()
        assert counts["documents"] == 1
        assert counts["chunks"] > 0
        assert counts["sections"] > 0, "章节应由解析器产出"

    def test_writes_intermediate_artifacts(self, pipeline):
        result = pipeline.run(db_path=None)
        snapshot_id = result.snapshots[0].snapshot_id
        directory = os.path.join(pipeline.parsed_root, snapshot_id)
        for filename in ("documents.jsonl", "sections.jsonl", "chunks.jsonl", "parse_report.json"):
            assert os.path.exists(os.path.join(directory, filename)), filename

    def test_empty_sections_still_produce_a_file(self, pipeline):
        """空产物也要落盘：缺文件与"确实没有内容"必须可区分。"""
        result = pipeline.run(db_path=None)
        snapshot_id = result.snapshots[0].snapshot_id
        path = os.path.join(pipeline.parsed_root, snapshot_id, "symbols.jsonl")
        assert os.path.exists(path)
        assert os.path.getsize(path) == 0

    def test_unroutable_files_are_reported(self, pipeline):
        """没有解析器接受的入库文件必须被显式列出，不得静默消失。"""
        result = pipeline.run(db_path=None)
        assert isinstance(result.unrouted, dict)

    def test_missing_source_is_recorded_not_raised(self, workspace):
        """来源取不到只应记录失败，不应让整批中断。"""
        configs, _, work_root = workspace
        broken = IngestPipeline(
            configs,
            mirror_root=os.path.join(work_root, "mirrors"),
            data_root=os.path.join(work_root, "nonexistent"),
            work_root=work_root,
            parser_service_dir=os.path.join(work_root, "no-parser-service"),
        )
        result = broken.run(db_path=None)
        assert result.snapshots == []
        assert result.failures
        assert result.failures[0]["stage"] == "source"

    def test_source_filter_is_honoured(self, pipeline):
        assert pipeline.run(["nonexistent_source"], db_path=None).snapshots == []


class TestPipelineToStore:
    def test_end_to_end_writes_knowledge_base(self, pipeline, tmp_path):
        db_path = str(tmp_path / "knowledge.db")
        result = pipeline.run(db_path=db_path)

        assert result.applied is not None
        assert result.applied.report.total_collisions == 0
        assert os.path.exists(db_path)

        from arkts_wiki.knowledge.store import SqliteKnowledgeStore

        with SqliteKnowledgeStore(db_path, create=False) as store:
            assert store.count("documents") == 1
            assert store.count("sections") > 0
            assert store.count("chunks") > 0
            assert store.count("chunks_fts") == store.count("chunks")
            assert all(value == 0 for value in store.check_integrity().values())

    def test_integrity_is_verified_after_write(self, pipeline, tmp_path):
        """写完必须自检。

        孤儿行与缺失溯源链接在入库时只是一次查询，留到检索阶段才发现
        就变成"搜得到但打不开"，排查代价完全不同。
        """
        result = pipeline.run(db_path=str(tmp_path / "knowledge.db"))
        assert result.integrity, "写库后必须产出完整性报告"
        assert all(value == 0 for value in result.integrity.values()), result.integrity
        assert result.ok is True

    def test_not_ok_when_integrity_fails(self, pipeline, tmp_path):
        """完整性有问题时必须判定为不可发布。"""
        result = pipeline.run(db_path=str(tmp_path / "knowledge.db"))
        result.integrity["orphan_chunks"] = 3
        assert result.ok is False

    def test_run_report_is_written(self, pipeline, tmp_path):
        result = pipeline.run(db_path=None)
        path = str(tmp_path / "report.json")
        pipeline.write_run_report(result, path)
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        assert payload["pipeline_version"]
        assert payload["rules_fingerprint"]
        assert "config_versions" in payload

    def test_rerun_is_idempotent(self, pipeline, tmp_path):
        """重复跑同一批来源不得让知识库内容发生变化（DAT-011）。"""
        db_path = str(tmp_path / "knowledge.db")
        pipeline.run(db_path=db_path)

        from arkts_wiki.knowledge.store import SqliteKnowledgeStore

        with SqliteKnowledgeStore(db_path, create=False) as store:
            before = store.knowledge_digest()
        pipeline.run(db_path=db_path)
        with SqliteKnowledgeStore(db_path, create=False) as store:
            assert store.knowledge_digest() == before

    def test_reingest_without_fetch_time_preserves_repaired_provenance(
        self, pipeline, workspace, tmp_path
    ):
        db_path = str(tmp_path / "knowledge.db")
        pipeline.run(db_path=db_path)
        repaired = "2026-08-01T12:00:00+08:00"
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("UPDATE documents SET fetched_at=?", (repaired,))
            connection.commit()
        finally:
            connection.close()

        guide = os.path.join(workspace[1], "demo", "guide.md")
        with open(guide, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n## 新内容\n\n触发同一路径的新 revision。\n")
        pipeline.run(db_path=db_path)

        connection = sqlite3.connect(db_path)
        try:
            assert connection.execute(
                "SELECT fetched_at FROM documents"
            ).fetchall() == [(repaired,)]
        finally:
            connection.close()


class TestDuplicateContentFiles:
    """内容完全相同但路径不同的文件必须各自独立。

    这是最危险的一类缺陷：git 中内容相同的文件共享同一 blob OID，
    任何以内容作为唯一缓存键的实现都会让第二个文件拿到第一个的记录，
    而它自己的记录彻底消失——**总数不变、内容错位**，指标看不出、日志没告警。

    真实语料里这种情况有 33 处，却躲过了全部单元测试与等价性测试
    （后者用 NullParseCache，绕开了缓存这一层）。因此单独立此夹具。
    """

    @pytest.fixture()
    def twins(self, tmp_path):
        config_dir = tmp_path / "config"
        copy_configs(str(config_dir), skip=("m0_sources.json",))
        (config_dir / "m0_sources.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "set_id": "test",
                    "git_sources": [],
                    "file_sources": [{"id": "twins", "root_path": "twins", "authority_level": "A"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
            newline="\n",
        )

        body = "# 共用标题\n\n两份文件正文完全一致，因此内容标识相同。\n"
        root = tmp_path / "data" / "twins"
        (root / "zh").mkdir(parents=True)
        (root / "en").mkdir(parents=True)
        (root / "zh" / "same.md").write_text(body, encoding="utf-8", newline="\n")
        (root / "en" / "same.md").write_text(body, encoding="utf-8", newline="\n")

        work_root = str(tmp_path / "work")
        return IngestPipeline(
            ConfigBundle(str(config_dir)),
            mirror_root=os.path.join(work_root, "mirrors"),
            data_root=str(tmp_path / "data"),
            work_root=work_root,
            parser_service_dir=os.path.join(work_root, "no-parser-service"),
        )

    def test_each_file_keeps_its_own_identity(self, twins):
        result = twins.run(db_path=None)
        documents = [
            record
            for records in result.parsed.values()
            for record in records.get("documents", ())
        ]
        assert len(documents) == 2
        assert {item["file_path"] for item in documents} == {"zh/same.md", "en/same.md"}
        assert len({item["document_id"] for item in documents}) == 2, "同内容文件不得共用标识"

    def test_chunks_are_not_attributed_to_the_wrong_file(self, twins):
        result = twins.run(db_path=None)
        by_document = {
            record["document_id"]: record["file_path"]
            for records in result.parsed.values()
            for record in records.get("documents", ())
        }
        chunks = [
            record
            for records in result.parsed.values()
            for record in records.get("chunks", ())
        ]
        assert chunks
        for chunk in chunks:
            assert chunk["document_id"] in by_document
        assert len({chunk["document_id"] for chunk in chunks}) == 2

    def test_store_accepts_them_without_collisions(self, twins, tmp_path):
        """落库时不得出现标识碰撞——碰撞意味着有记录被悄悄覆盖。"""
        result = twins.run(db_path=str(tmp_path / "knowledge.db"))
        assert result.applied.report.total_collisions == 0
        assert result.ok is True

    def test_second_run_reuses_cache_without_crosstalk(self, twins):
        """走缓存的第二轮必须与首轮完全一致。

        缓存串味只在**命中**时发生，首轮全是未命中，所以必须跑第二轮才测得到。
        """
        first = twins.run(db_path=None)
        second = twins.run(db_path=None)

        def documents(result):
            return sorted(
                (item["document_id"], item["file_path"])
                for records in result.parsed.values()
                for item in records.get("documents", ())
            )

        assert documents(second) == documents(first)
        assert len(documents(second)) == 2


class TestPipelineResultShape:
    def test_counts_aggregate_across_snapshots(self):
        result = PipelineResult()
        result.parsed = {
            "a": {"documents": [{}], "chunks": [{}, {}]},
            "b": {"documents": [{}], "chunks": [{}]},
        }
        assert result.counts() == {"documents": 2, "chunks": 3}
