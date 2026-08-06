"""工程配置解析与结构关系构建（对应 DAT-006、DAT-007、DAT-016c、DAT-016d、SCP-004）。

产出两类记录：

* ``configs``：项目与模块的配置上下文，含 API Level 证据与运行时口径。
  JSON5 不单独成为正文页面，只作为上下文关联到所属工程与场景（DAT-006）。
* ``relations``：项目—模块—文件—配置—文档的结构关系，全部为显式证据（置信度 1.0）。

本解析器覆写批接口而非使用逐文件骨架，因为模块归属必须跨文件判定；
它通过 ``ParseContext.files`` 获得全局视图（ARCHITECTURE.md §3.2.1）。
"""

from __future__ import annotations

import os
from typing import Any, Sequence

from ...identity import relation_id
from ..contracts import ParseContext, ParseResult, SnapshotFile
from .. import Parser

__all__ = ["Json5ConfigParser", "project_key", "module_key", "file_key"]

APP_CONFIG = "build-profile.json5"
MODULE_CONFIG = "module.json5"
PACKAGE_CONFIG = "oh-package.json5"
APP_JSON = "app.json5"


def project_key(repo_path: str) -> str:
    return f"project:{repo_path}"


def module_key(repo_path: str, module_root: str) -> str:
    return f"module:{repo_path}#{module_root}"


def file_key(repo_path: str, path: str) -> str:
    """文件自然键。

    必须带仓库路径：不同示例工程里同名路径极其常见（如
    ``entry/src/main/ets/pages/Index.ets``）。不限定仓库会让两个工程的
    同名文件指向同一个端点，进而产生相同的 relation_id 而相互覆盖。
    与 ``project:`` / ``module:`` 保持同一限定方式。
    """
    return f"file:{repo_path}#{path}"


def _dirname(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _nearest_root(file_path: str, roots: Sequence[str]) -> str | None:
    """返回包含该文件且路径最长（最近）的根。"""
    best: str | None = None
    for root in roots:
        prefix = f"{root}/" if root else ""
        if file_path.startswith(prefix):
            if best is None or len(root) > len(best):
                best = root
    return best


class Json5ConfigParser(Parser):
    parser_id = "json5_config"
    parser_version = "1.0.0"
    accepts_categories = frozenset({"json5"})
    accepts_roles = frozenset({"config"})

    def parse(self, ctx: ParseContext, files: Sequence[SnapshotFile]) -> ParseResult:
        import json5

        result = self._new_result()
        snapshot = ctx.snapshot
        all_files = ctx.included_files() or list(files)

        config_data: dict[str, Any] = {}
        for file in files:
            if not self.accepts(file):
                continue
            abs_path = os.path.join(ctx.stage_dir, file.path.replace("/", os.sep))
            try:
                with open(abs_path, encoding="utf-8-sig") as handle:
                    config_data[file.path] = json5.load(handle)
            except Exception as exc:  # noqa: BLE001 - 配置解析失败必须记录（DAT-010）
                result.failures.append(
                    {
                        "stage": f"parse:{self.parser_id}",
                        "item_id": file.path,
                        "reason": f"{type(exc).__name__}: {exc}",
                        "retryable": False,
                    }
                )

        app_roots = sorted({_dirname(path) for path in config_data if path.endswith(APP_CONFIG)})
        module_roots = sorted(
            {_dirname(_dirname(_dirname(path))) for path in config_data if path.endswith(MODULE_CONFIG)}
        )
        if not app_roots:
            app_roots = [""]

        project = project_key(snapshot.repo_path)

        def add_relation(kind: str, source: str, target: str, evidence: str, confidence: float = 1.0, **extra) -> None:
            result.relations.append(
                {
                    "schema_version": 1,
                    "relation_id": relation_id(kind, source, target),
                    "kind": kind,
                    "source": source,
                    "target": target,
                    "confidence": confidence,
                    "evidence": evidence,
                    "repo_path": snapshot.repo_path,
                    "snapshot_id": snapshot.snapshot_id,
                    **extra,
                }
            )

        # 应用级配置携带版本与口径证据（DAT-016c / DAT-016d）
        api_levels: dict[str, list] = {}
        runtime_os: list[str] = []
        for path, data in config_data.items():
            if path.endswith(APP_CONFIG) and isinstance(data, dict):
                for product in (data.get("app", {}) or {}).get("products", []) or []:
                    for key in ("compileSdkVersion", "compatibleSdkVersion", "targetSdkVersion"):
                        if key in product:
                            api_levels.setdefault(key, []).append(product[key])
                    if "runtimeOS" in product:
                        runtime_os.append(product["runtimeOS"])
                add_relation(
                    "project_has_config",
                    project,
                    file_key(snapshot.repo_path, path),
                    "build-profile.json5 存在于项目根",
                )
            elif path.endswith(APP_JSON):
                add_relation("project_has_config", project, file_key(snapshot.repo_path, path), "app.json5")

        modules: list[dict] = []
        for module_root in module_roots:
            module = module_key(snapshot.repo_path, module_root)
            module_config_path = (
                f"{module_root}/src/main/{MODULE_CONFIG}" if module_root else f"src/main/{MODULE_CONFIG}"
            )
            module_meta = config_data.get(module_config_path) or {}
            module_info = module_meta.get("module", {}) if isinstance(module_meta, dict) else {}
            modules.append(
                {
                    "module_key": module,
                    "module_root": module_root,
                    "name": module_info.get("name"),
                    "type": module_info.get("type"),
                    "device_types": module_info.get("deviceTypes"),
                    "abilities": [
                        ability.get("name")
                        for ability in (module_info.get("abilities") or [])
                        if isinstance(ability, dict)
                    ],
                    "pages": module_info.get("pages"),
                }
            )
            add_relation("project_has_module", project, module, f"模块根 {module_root or '<repo>'}")
            if module_config_path in config_data:
                add_relation(
                    "module_has_config", module, file_key(snapshot.repo_path, module_config_path), "module.json5"
                )
            package_path = f"{module_root}/{PACKAGE_CONFIG}" if module_root else PACKAGE_CONFIG
            if package_path in config_data:
                add_relation(
                    "module_has_config", module, file_key(snapshot.repo_path, package_path), "oh-package.json5"
                )

        # 说明文档归属：优先归到最近的模块，否则归到项目
        for file in all_files:
            if file.category != "md":
                continue
            module_root = _nearest_root(file.path, module_roots) if module_roots else None
            if module_root is not None:
                add_relation(
                    "module_has_doc",
                    module_key(snapshot.repo_path, module_root),
                    file_key(snapshot.repo_path, file.path),
                    "文档位于模块目录内",
                )
            else:
                add_relation(
                    "project_has_doc",
                    project,
                    file_key(snapshot.repo_path, file.path),
                    "文档位于项目目录内",
                )

        # 源码归属
        for file in all_files:
            if file.ingest_role != "source":
                continue
            module_root = _nearest_root(file.path, module_roots) if module_roots else None
            if module_root is not None:
                add_relation(
                    "module_has_file",
                    module_key(snapshot.repo_path, module_root),
                    file_key(snapshot.repo_path, file.path),
                    "文件路径包含于模块/项目目录",
                )
            else:
                add_relation(
                    "project_has_file",
                    project,
                    file_key(snapshot.repo_path, file.path),
                    "文件路径包含于模块/项目目录",
                )

        result.configs.append(
            {
                "schema_version": 1,
                "project_key": project,
                "snapshot_id": snapshot.snapshot_id,
                "repo_path": snapshot.repo_path,
                "commit": snapshot.commit,
                "authority_level": snapshot.authority_level,
                "corpus_dialect": snapshot.corpus_dialect,
                "app_roots": app_roots,
                "modules": modules,
                "api_level_evidence": api_levels,
                "runtime_os": sorted(set(runtime_os)),
                "version_status": "source_inferred" if api_levels else "unknown",
                "config_files": sorted(config_data),
            }
        )

        result.report.update(
            {
                "parser_id": self.parser_id,
                "parser_version": self.parser_version,
                "config_files": len(config_data),
                "modules": len(modules),
                "counts": result.counts(),
            }
        )
        return result
