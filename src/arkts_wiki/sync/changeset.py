"""变更集：从上一次已处理状态到目标提交的差异（ARCHITECTURE.md §3.1）。

差异基于 **`refs/wiki/prev`** 而不是完整历史（ADR-007）。语料仓库全部是浅克隆，
`unshallow` 的网络与磁盘代价极高；而只要在每次成功处理后把 `refs/wiki/prev`
指向当次提交，下次就能用 `diff-tree` 得到精确差异——已用夹具验证其分类结果
与完整历史逐条一致。

**不变式**：``changes`` 中只允许 ``A|M|D``。git 判定的重命名一律展开为
``D``(旧路径) + ``A``(新路径)，语义单独保存在 ``rename_relations``。
理由见 §4.7：相似度无法区分"真重命名"与"内容雷同的不同文档"
（实测跨目录样本相似度可达 99%）。展开后，误判的最坏后果只是一条低置信度关系，
而墓碑与旧链接可解析性恒成立。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterator, Literal, Sequence

from ..errors import ContractViolation
from ..logging_setup import StageLogger
from ..metrics import metrics
from . import gitmirror

__all__ = [
    "CHANGESET_VERSION",
    "PREV_REF",
    "ChangeSet",
    "FileChange",
    "RenameRelation",
    "ChangeSetBuilder",
    "cross_directory_penalty",
]

CHANGESET_VERSION = "changeset-1.0.0"

# 每次成功处理后指向当次提交，作为下次差异的基准
PREV_REF = "refs/wiki/prev"

# 跨目录重命名的置信度折扣：同名文件在不同目录下往往是各自独立的文档，
# 而非同一份内容移动过去
CROSS_DIRECTORY_FACTOR = 0.6

Status = Literal["A", "M", "D"]
Trigger = Literal["manual", "scheduled", "webhook", "initial"]

# git diff-tree -z 的记录形如 :<旧模式> <新模式> <旧oid> <新oid> <状态>\0<路径>[\0<新路径>]
_RAW_RE = re.compile(
    r"^:(?P<old_mode>\d{6}) (?P<new_mode>\d{6}) (?P<old_oid>[0-9a-f]+) (?P<new_oid>[0-9a-f]+) "
    r"(?P<status>[A-Z])(?P<score>\d*)$"
)

_NULL_OID_RE = re.compile(r"^0+$")


@dataclass(frozen=True, slots=True)
class FileChange:
    status: Status
    path: str
    old_blob: str | None = None
    new_blob: str | None = None

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "path": self.path,
            "old_blob": self.old_blob,
            "new_blob": self.new_blob,
        }


@dataclass(frozen=True, slots=True)
class RenameRelation:
    """疑似重命名。**不影响** ``changes`` 的内容，只承载语义。"""

    source_path: str
    target_path: str
    similarity: int
    same_directory: bool
    confidence: float

    def to_dict(self) -> dict:
        return {
            "source_path": self.source_path,
            "target_path": self.target_path,
            "similarity": self.similarity,
            "same_directory": self.same_directory,
            "confidence": round(self.confidence, 4),
        }


@dataclass
class ChangeSet:
    repo_path: str
    source_id: str
    new_commit: str
    old_commit: str | None = None
    trigger: Trigger = "manual"
    rules_fingerprint: str = ""
    changes: list[FileChange] = field(default_factory=list)
    rename_relations: list[RenameRelation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_initial(self) -> bool:
        """首次处理：没有基准可比，全部内容都是新增。"""
        return self.old_commit is None

    @property
    def unchanged(self) -> bool:
        return not self.changes

    def paths(self, *statuses: Status) -> list[str]:
        wanted = set(statuses) if statuses else {"A", "M", "D"}
        return [item.path for item in self.changes if item.status in wanted]

    def stats(self) -> dict[str, int]:
        counts = {"A": 0, "M": 0, "D": 0}
        for item in self.changes:
            counts[item.status] += 1
        return {
            "added": counts["A"],
            "modified": counts["M"],
            "deleted": counts["D"],
            "total": len(self.changes),
            "renames": len(self.rename_relations),
        }

    def validate(self) -> None:
        """校验不变式；违反属程序缺陷，必须立即暴露。"""
        seen: set[str] = set()
        for item in self.changes:
            if item.status not in ("A", "M", "D"):
                raise ContractViolation(f"变更集只允许 A/M/D，实际为 {item.status}（{item.path}）")
            if item.path in seen:
                raise ContractViolation(f"同一路径在变更集中出现多次: {item.path}")
            seen.add(item.path)
            if item.status == "A" and not item.new_blob:
                raise ContractViolation(f"新增项缺少 new_blob: {item.path}")
            if item.status == "D" and not item.old_blob:
                raise ContractViolation(f"删除项缺少 old_blob: {item.path}")
            if item.status == "M" and not (item.old_blob and item.new_blob):
                raise ContractViolation(f"修改项缺少 blob 标识: {item.path}")

    def to_dict(self) -> dict:
        return {
            "changeset_version": CHANGESET_VERSION,
            "repo_path": self.repo_path,
            "source_id": self.source_id,
            "old_commit": self.old_commit,
            "new_commit": self.new_commit,
            "trigger": self.trigger,
            "rules_fingerprint": self.rules_fingerprint,
            "changes": [item.to_dict() for item in self.changes],
            "rename_relations": [item.to_dict() for item in self.rename_relations],
            "stats": self.stats(),
            "warnings": list(self.warnings),
        }


def cross_directory_penalty(source_path: str, target_path: str) -> tuple[bool, float]:
    """判断是否同目录，并给出置信度系数。"""
    same = _dirname(source_path) == _dirname(target_path)
    return same, 1.0 if same else CROSS_DIRECTORY_FACTOR


def _dirname(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _blob_or_none(oid: str) -> str | None:
    return None if _NULL_OID_RE.match(oid) else oid


class ChangeSetBuilder:
    """从裸镜像计算变更集。"""

    def __init__(self, mirror_path: str, *, rename_detection: bool = True) -> None:
        self._mirror = mirror_path
        self._rename_detection = rename_detection
        self._log = StageLogger("sync.changeset")

    def previous_commit(self) -> str | None:
        """读取上次成功处理的提交；没有则说明是首次。"""
        try:
            return gitmirror.resolve_commit(self._mirror, PREV_REF)
        except gitmirror.GitMirrorError:
            return None

    def build(
        self,
        source: dict,
        new_commit: str,
        *,
        old_commit: str | None = None,
        trigger: Trigger = "manual",
        rules_fingerprint: str = "",
    ) -> ChangeSet:
        repo_path = source.get("repo_path") or source["root_path"]
        base = old_commit if old_commit is not None else self.previous_commit()
        changeset = ChangeSet(
            repo_path=repo_path,
            source_id=source["id"],
            new_commit=new_commit,
            old_commit=base,
            trigger="initial" if base is None else trigger,
            rules_fingerprint=rules_fingerprint,
        )

        if base is None:
            # 首次处理没有基准，全树视为新增；由调用方决定是否走全量路径
            changeset.warnings.append("没有上次处理记录，按首次全量处理")
            for entry in gitmirror.ls_tree(self._mirror, new_commit):
                if entry["mode"] in gitmirror.MODE_BLOB:
                    changeset.changes.append(
                        FileChange(status="A", path=entry["path"], new_blob=entry["oid"])
                    )
        elif base == new_commit:
            self._log.info("no_commit_change", repo_path=repo_path, commit=new_commit)
        else:
            self._absorb_diff(changeset, base, new_commit)

        changeset.validate()
        metrics.increment("sync.changesets_built")
        metrics.set_gauge("sync.changed_files", len(changeset.changes), repo=repo_path)
        self._log.info(
            "changeset_built",
            repo_path=repo_path,
            old_commit=base,
            new_commit=new_commit,
            **changeset.stats(),
        )
        return changeset

    # -- 内部 -----------------------------------------------------------

    def _absorb_diff(self, changeset: ChangeSet, old_commit: str, new_commit: str) -> None:
        args = ["diff-tree", "-r", "-z", "--no-commit-id"]
        if self._rename_detection:
            # 开启重命名检测只为拿到 similarity；结果仍会被展开为 D + A
            args.append("-M")
        args.extend([old_commit, new_commit])
        raw = gitmirror.run(self._mirror, args, timeout=900)

        for record in _iter_raw_records(raw):
            self._absorb_record(changeset, record)

    def _absorb_record(self, changeset: ChangeSet, record: tuple[re.Match, list[str]]) -> None:
        match, paths = record
        status = match.group("status")
        old_blob = _blob_or_none(match.group("old_oid"))
        new_blob = _blob_or_none(match.group("new_oid"))

        if status in ("R", "C"):
            source_path, target_path = paths[0], paths[1]
            similarity = int(match.group("score") or 0)
            same_directory, factor = cross_directory_penalty(source_path, target_path)
            changeset.rename_relations.append(
                RenameRelation(
                    source_path=source_path,
                    target_path=target_path,
                    similarity=similarity,
                    same_directory=same_directory,
                    confidence=(similarity / 100) * factor,
                )
            )
            if status == "R":
                # 重命名：旧路径消失、新路径出现。身份由路径决定，因此必须展开。
                changeset.changes.append(
                    FileChange(status="D", path=source_path, old_blob=old_blob)
                )
            changeset.changes.append(
                FileChange(status="A", path=target_path, new_blob=new_blob)
            )
            return

        path = paths[0]
        if status == "A":
            changeset.changes.append(FileChange(status="A", path=path, new_blob=new_blob))
        elif status == "D":
            changeset.changes.append(FileChange(status="D", path=path, old_blob=old_blob))
        elif status in ("M", "T"):
            # T 是模式变化（如普通文件变符号链接）。内容判定交给摄取规则，
            # 这里统一按修改处理，避免在差异层重复实现安全判定。
            changeset.changes.append(
                FileChange(status="M", path=path, old_blob=old_blob, new_blob=new_blob)
            )
        else:
            changeset.warnings.append(f"未知差异状态 {status}: {path}")


def _iter_raw_records(raw: str) -> Iterator[tuple[re.Match, list[str]]]:
    """解析 ``diff-tree -z`` 输出。

    ``-z`` 下元数据行与路径都以 NUL 分隔，且重命名比普通变更多一个路径字段，
    因此必须按状态决定读取几个路径，不能按固定步长切分。
    """
    fields = [item for item in raw.split("\0") if item != ""]
    index = 0
    while index < len(fields):
        match = _RAW_RE.match(fields[index])
        if match is None:
            index += 1
            continue
        wanted = 2 if match.group("status") in ("R", "C") else 1
        paths = fields[index + 1 : index + 1 + wanted]
        if len(paths) < wanted:
            break
        yield match, paths
        index += 1 + wanted
