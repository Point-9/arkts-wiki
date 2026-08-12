"""配置集合与规则指纹（ARCHITECTURE.md §4.3）。

所有版本化规则配置集中于 ``config/``，由本模块统一加载。

两条强制约束：

1. **发布清单的版本区必须由本模块自动生成**，禁止在业务代码中手工拼装版本字典
   （手工拼装会在新增配置时静默漏项，使发布清单失去可回溯性，违反 AC-DAT-10）。
2. **规则指纹参与无变化短路判定**：仅当 commit 与 ``rules_fingerprint`` 均未变化时
   才允许跳过重建（GIT-005）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterator, Mapping

from ..errors import ConfigurationError
from ..identity import hash_parts

__all__ = ["ConfigFile", "ConfigBundle", "DEFAULT_CONFIG_DIR"]

DEFAULT_CONFIG_DIR = "config"

# 已知配置文件及其版本字段名。新增配置必须在此登记，否则加载时报错，
# 以此保证「新增配置必然进入发布清单」。
_KNOWN_CONFIGS: dict[str, str] = {
    "ingest_rules.json": "rules_version",
    "chunking.json": "chunking_profile_version",
    "retrieval.json": "retrieval_profile_version",
    "corpus_profile.json": "corpus_profile_version",
    "corpus_ingest.json": "corpus_ingest_profile_version",
    "governance.json": "governance_profile_version",
    "search_capabilities.json": "search_capabilities_profile_version",
    "ai.json": "ai_profile_version",
    "manual_spaces.json": "manual_spaces_version",
    "m0_sources.json": "set_id",
}

# 不参与规则指纹的配置：它们不影响任何派生产物（切片、知识事实、索引）。
#
# 指纹的用途是「无变化短路」与发布标识。把 AI 运行参数算进去，意味着调一个
# 检索次数上限就会使 rules_fingerprint 变化 -> 索引发布 ID 变化 -> 全量重摄取
# 与重嵌入（实测约 1 小时）。这些配置仍然登记在册并进入发布清单，可追溯性不受影响。
_NON_DERIVING_CONFIGS = frozenset({"ai.json"})


@dataclass(frozen=True, slots=True)
class ConfigFile:
    name: str
    path: str
    data: Mapping[str, Any]
    version: str
    sha256: str

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


class ConfigBundle:
    """一次性加载全部规则配置，并计算可用于短路判定的指纹。"""

    __slots__ = ("_dir", "_files", "_fingerprint")

    def __init__(self, config_dir: str = DEFAULT_CONFIG_DIR) -> None:
        self._dir = os.path.abspath(config_dir)
        if not os.path.isdir(self._dir):
            raise ConfigurationError(f"配置目录不存在: {self._dir}")
        self._files = self._load()
        self._fingerprint = self._compute_fingerprint()

    def _load(self) -> dict[str, ConfigFile]:
        files: dict[str, ConfigFile] = {}
        for name, version_key in _KNOWN_CONFIGS.items():
            path = os.path.join(self._dir, name)
            if not os.path.exists(path):
                raise ConfigurationError(f"缺少已登记的配置文件: {path}")
            with open(path, "rb") as handle:
                raw = handle.read()
            try:
                data = json.loads(raw.decode("utf-8-sig"))
            except json.JSONDecodeError as exc:
                raise ConfigurationError(f"配置文件不是合法 JSON: {path}（{exc}）") from exc
            if version_key not in data:
                raise ConfigurationError(f"配置文件缺少版本字段 {version_key}: {path}")
            files[name] = ConfigFile(
                name=name,
                path=path,
                data=data,
                version=str(data[version_key]),
                sha256=hash_parts("config", name, raw.decode("utf-8", "replace")),
            )
        return files

    def _compute_fingerprint(self) -> str:
        """指纹覆盖全部**影响派生产物**的配置，任一变化都会改变指纹。"""
        parts: list[str] = []
        for name in sorted(self._files):
            if name in _NON_DERIVING_CONFIGS:
                continue
            entry = self._files[name]
            parts.append(f"{name}={entry.version}:{entry.sha256}")
        return hash_parts("rules", *parts, length=24)

    @property
    def config_dir(self) -> str:
        return self._dir

    @property
    def rules_fingerprint(self) -> str:
        return self._fingerprint

    def __contains__(self, name: str) -> bool:
        return name in self._files

    def __iter__(self) -> Iterator[ConfigFile]:
        return iter(self._files[name] for name in sorted(self._files))

    def file(self, name: str) -> ConfigFile:
        if name not in self._files:
            raise ConfigurationError(f"未登记的配置文件: {name}（登记表见 config.bundle._KNOWN_CONFIGS）")
        return self._files[name]

    # 常用配置的便捷访问，避免调用方到处写字符串字面量
    @property
    def ingest_rules(self) -> ConfigFile:
        return self.file("ingest_rules.json")

    @property
    def chunking(self) -> ConfigFile:
        return self.file("chunking.json")

    @property
    def retrieval(self) -> ConfigFile:
        return self.file("retrieval.json")

    @property
    def corpus(self) -> ConfigFile:
        return self.file("corpus_profile.json")

    @property
    def corpus_ingest(self) -> ConfigFile:
        return self.file("corpus_ingest.json")

    @property
    def governance(self) -> ConfigFile:
        return self.file("governance.json")

    @property
    def search_capabilities(self) -> ConfigFile:
        return self.file("search_capabilities.json")

    @property
    def ai(self) -> ConfigFile:
        return self.file("ai.json")

    @property
    def manual_spaces(self) -> ConfigFile:
        return self.file("manual_spaces.json")

    @property
    def sources(self) -> ConfigFile:
        return self.file("m0_sources.json")

    def manifest_versions(self) -> dict[str, Any]:
        """供发布清单直接使用的版本区，自动覆盖全部已登记配置。"""
        return {
            "rules_fingerprint": self._fingerprint,
            "config_dir": self._dir,
            "files": {
                entry.name: {"version": entry.version, "sha256": entry.sha256}
                for entry in self
            },
        }
