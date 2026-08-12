"""横切模块单元测试：配置集合、安全闸、锁、失败收集。"""

from __future__ import annotations

import json
import os
import socket

import pytest

from arkts_wiki.config import ConfigBundle
from arkts_wiki.errors import ConfigurationError, FailureCollector
from arkts_wiki.locks import LockError, RepositoryLock
from arkts_wiki.safety import PathSafety, ReadOnlyGuard, SecretScanner

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class TestConfigBundle:
    def test_loads_all_registered_configs(self):
        bundle = ConfigBundle(os.path.join(REPO_ROOT, "config"))
        names = {entry.name for entry in bundle}
        assert {
            "ingest_rules.json",
            "chunking.json",
            "retrieval.json",
            "corpus_profile.json",
        } <= names
        assert bundle.corpus.data == bundle.file("corpus_profile.json").data
        assert bundle.corpus.version == "corpus-profile-1.0.0"
        primary = bundle.corpus["primary_documents"]
        manual = bundle.corpus["manual_documents"]
        assert primary["repo_path"] == "official/openharmony_gitcode/docs"
        assert primary["source_commit"] == (
            "189e0f2ddb93682c9e9d3e493007d35e35d105dd"
        )
        assert primary["path_prefix"] == "zh-cn/"
        assert manual["repo_path_prefix"] == "manual/"
        assert manual["lifecycle_states"] == ["published"]
        assert bundle.corpus["preserve_symbols"] is True
        assert bundle.corpus["release_notes"] == "include_under_primary_prefix"

    def test_fingerprint_is_stable(self):
        directory = os.path.join(REPO_ROOT, "config")
        assert ConfigBundle(directory).rules_fingerprint == ConfigBundle(directory).rules_fingerprint

    def test_fingerprint_changes_with_content(self, tmp_path):
        source = os.path.join(REPO_ROOT, "config")
        target = tmp_path / "config"
        target.mkdir()
        for name in os.listdir(source):
            if name.endswith(".json"):
                (target / name).write_bytes((os.path.join(source, name) and open(os.path.join(source, name), "rb").read()))
        first = ConfigBundle(str(target)).rules_fingerprint

        chunking = json.loads((target / "chunking.json").read_text(encoding="utf-8"))
        chunking["target_max_chars"] = chunking["target_max_chars"] + 1
        (target / "chunking.json").write_text(json.dumps(chunking, ensure_ascii=False), encoding="utf-8")

        second = ConfigBundle(str(target)).rules_fingerprint
        assert second != first

        profile = json.loads((target / "corpus_profile.json").read_text(encoding="utf-8"))
        profile["release_notes"] = "exclude"
        (target / "corpus_profile.json").write_text(
            json.dumps(profile, ensure_ascii=False), encoding="utf-8"
        )

        assert ConfigBundle(str(target)).rules_fingerprint != second

    def test_missing_registered_file_is_fatal(self, tmp_path):
        (tmp_path / "ingest_rules.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigurationError):
            ConfigBundle(str(tmp_path))

    def test_manifest_versions_cover_every_file(self):
        bundle = ConfigBundle(os.path.join(REPO_ROOT, "config"))
        versions = bundle.manifest_versions()
        assert set(versions["files"]) == {entry.name for entry in bundle}
        assert versions["rules_fingerprint"] == bundle.rules_fingerprint


class TestPathSafety:
    @pytest.mark.parametrize(
        "path",
        [
            "../escape.md",
            "a/../../b.md",
            "/abs/path.md",
            "C:/win.md",
            "a/b\\c.md",
            "docs/CON.md",
            "docs/trailing ",
            "docs/trailing.",
        ],
    )
    def test_rejects_unsafe_paths(self, path):
        assert PathSafety.check_relpath(path).ok is False

    @pytest.mark.parametrize(
        "path",
        [
            "docs/a.md",
            "zh-cn/application-dev/ui/x.md",
            "api/@ohos.arkui.UIContext.d.ts",
            "docs/name with space.md",
        ],
    )
    def test_accepts_normal_paths(self, path):
        assert PathSafety.check_relpath(path).ok is True

    def test_assert_within_blocks_escape(self, tmp_path):
        root = tmp_path / "stage"
        root.mkdir()
        with pytest.raises(PermissionError):
            PathSafety.assert_within(str(tmp_path / "outside.md"), str(root))

    def test_assert_within_allows_inside(self, tmp_path):
        root = tmp_path / "stage"
        root.mkdir()
        assert PathSafety.assert_within(str(root / "a" / "b.md"), str(root)).startswith(str(root))

    def test_size_limit(self):
        assert PathSafety.check_size(10, 100).ok is True
        assert PathSafety.check_size(1000, 100).ok is False
        assert PathSafety.check_size(None, 100).ok is True


class TestSecretScanner:
    def test_detects_private_key(self):
        hits = SecretScanner.scan("前置\n-----BEGIN RSA PRIVATE KEY-----\nMIIE")
        assert any(h["rule"] == "private_key" for h in hits)
        assert hits[0]["line"] == 2

    def test_detects_token_assignment(self):
        hits = SecretScanner.scan('const api_key = "abcdefghijklmnopqrstuvwx"')
        assert hits

    def test_clean_text_has_no_hits(self):
        assert SecretScanner.scan("这是一段普通的 ArkTS 文档，说明 @State 的用法。") == []

    def test_redact_removes_secret(self):
        redacted, count = SecretScanner.redact("token = 'abcdefghijklmnopqrstuvwx'")
        assert count >= 1
        assert "abcdefghijklmnopqrstuvwx" not in redacted


class TestReadOnlyGuard:
    def test_blocks_write_into_protected_root(self, tmp_path):
        protected = tmp_path / "data"
        protected.mkdir()
        guard = ReadOnlyGuard([str(protected)])
        with pytest.raises(PermissionError):
            guard.assert_not_inside(str(protected / "repo" / "file.md"))

    def test_allows_write_outside(self, tmp_path):
        protected = tmp_path / "data"
        protected.mkdir()
        guard = ReadOnlyGuard([str(protected)])
        guard.assert_not_inside(str(tmp_path / "work" / "out.jsonl"))


class TestRepositoryLock:
    def test_exclusive_within_same_process(self, tmp_path):
        first = RepositoryLock(str(tmp_path), "official/docs")
        first.acquire()
        second = RepositoryLock(str(tmp_path), "official/docs")
        with pytest.raises(LockError):
            second.acquire()
        first.release()
        second.acquire()
        second.release()

    def test_context_manager_releases(self, tmp_path):
        with RepositoryLock(str(tmp_path), "repo") as lock:
            assert os.path.exists(lock.path)
        assert not os.path.exists(lock.path)

    def test_different_repos_do_not_block(self, tmp_path):
        with RepositoryLock(str(tmp_path), "repo-a"):
            with RepositoryLock(str(tmp_path), "repo-b"):
                pass

    def test_stale_lock_is_recovered(self, tmp_path):
        """持锁进程已消失且超时时，锁应被回收并留下回收痕迹。"""
        lock_path = tmp_path / "repo.lock"
        lock_path.write_text(
            json.dumps(
                {
                    "name": "repo",
                    "pid": 2**31 - 1,  # 几乎不可能存在的进程
                    "host": socket.gethostname(),
                    "acquired_at": "2020-01-01T00:00:00+08:00",
                    "payload": {},
                }
            ),
            encoding="utf-8",
        )
        os.utime(lock_path, (0, 0))

        recovering = RepositoryLock(str(tmp_path), "repo", stale_after=1)
        recovering.acquire()
        assert recovering.recovered_from is not None
        assert recovering.recovered_from.pid == 2**31 - 1
        recovering.release()

    def test_live_holder_is_not_stolen(self, tmp_path):
        """持锁进程仍存活时，即使超时也不得抢锁，否则长任务会被并发写入。"""
        holder = RepositoryLock(str(tmp_path), "repo")
        holder.acquire()
        os.utime(holder.path, (0, 0))
        with pytest.raises(LockError):
            RepositoryLock(str(tmp_path), "repo", stale_after=1).acquire()
        holder.release()


class TestFailureCollector:
    def test_collects_and_summarizes(self):
        collector = FailureCollector("parse")
        collector.add("a.md", "解析失败")
        collector.add("b.md", "超出体积上限", retryable=False)
        summary = collector.summary()
        assert summary["total"] == 2
        assert summary["retryable"] == 1

    def test_capture_exception(self):
        collector = FailureCollector("parse")
        try:
            raise ValueError("boom")
        except ValueError as exc:
            collector.capture("a.md", exc)
        assert len(collector) == 1

    def test_roundtrip_retryable_items(self, tmp_path):
        collector = FailureCollector("parse")
        collector.add("a.md", "可重试")
        collector.add("b.md", "不可重试", retryable=False)
        path = collector.write(str(tmp_path / "failures.jsonl"))
        assert FailureCollector.read_retryable(path) == ["a.md"]

    def test_empty_collector_writes_nothing(self, tmp_path):
        assert FailureCollector("parse").write(str(tmp_path / "failures.jsonl")) is None
