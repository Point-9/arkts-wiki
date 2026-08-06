# ArkTS 开发者 Wiki 系统架构说明书

| 项目 | 内容 |
|---|---|
| 文档编号 | ARKTS-WIKI-ARCH |
| 版本 | 1.0 |
| 状态 | 已确立，作为实施依据 |
| 日期 | 2026-08-05 |
| 上位文档 | `ARKTS_WIKI_SRS.md` v1.2（需求与验收标准） |
| 适用范围 | 本文规定系统分层、契约、横切规范与实施阶段。**实施必须遵循本文；如需偏离，先修订本文再改代码。** |

## 1. 架构目标与约束

### 1.1 目标

1. **可重建**：任何派生层可从原始证据 + 版本化规则完整重建（DAT-001、NFR-REL-002）。
2. **可增量**：变更处理代价与变更量成正比，而非与语料规模成正比（NFR-PERF-003）。
3. **可替换**：存储后端、解析器、检索后端可替换而不影响上层（DEC-006、DEC-009）。
4. **可验证**：每层有明确契约与不变式，重构不改变行为可被机器证明。
5. **可追溯**：任何一条可展示知识都能定位到来源、版本与位置（SEA-007）。

### 1.2 硬约束（来自实测）

| 约束 | 依据 |
|---|---|
| 全量重建不可作为常态更新手段 | M0 规模（14.4 万切片）全量发布构建 75.1 秒；M1 规模按 10—30 倍推算为 20—60 分钟，违反 NFR-PERF-003 的 10 分钟门槛 |
| 来源仓库全部为浅克隆 | 基线 `20260805_shallow`：950 个仓库 `shallow=950`、`history_complete=0`、`single_commit=950` |
| 增量差异不依赖完整历史 | 夹具验证：depth=1 + 固定 `refs/wiki/prev` 后 `diff-tree` 可用，且分类结果与完整历史逐条一致 |
| 标识哈希输入必须转义 | 实测未配对代理项字符使不同符号哈希相同，造成记录静默覆盖 |
| 相似度无法区分重命名与内容雷同 | 实测跨目录无关文档相似度达 99% |

### 1.3 非目标（本架构不解决）

- 不实现自动执行来源代码、Shell、Git 写操作（SRS §4.3）
- 不在 MVP 引入多集群、多租户与跨地域部署

## 2. 分层与职责

```mermaid
flowchart TB
    subgraph L0["L0 来源层（只读）"]
        A1["data/ 证据区"]
        A2["sync/mirrors 裸镜像"]
    end
    subgraph L1["L1 同步层"]
        B1[SourceRegistry]
        B2[SyncOrchestrator]
        B3[ChangeSetBuilder]
    end
    subgraph L2["L2 摄取层"]
        C1[SnapshotBuilder]
        C2[ParserRegistry]
        C3[ParseCache]
        C4[Normalizer]
    end
    subgraph L3["L3 知识层"]
        D1[KnowledgeStore]
        D2[Dedup / Translation / Relations]
        D3[Lifecycle / Tombstone]
    end
    subgraph L4["L4 索引层"]
        E1[IndexBuilder]
        E2[ReleaseManager]
    end
    subgraph L5["L5 服务层"]
        F1[SearchService]
        F2[AdminService]
        F3[AIService]
    end
    subgraph L6["L6 应用层"]
        G1[Web UI]
        G2[CLI]
    end
    L0 --> L1 --> L2 --> L3 --> L4 --> L5 --> L6
```

### 2.1 各层职责与禁止事项

| 层 | 职责 | 禁止 |
|---|---|---|
| **L0 来源层** | 保存只读证据区与裸镜像对象 | 任何写入 `data/`；执行来源仓库脚本或 hook |
| **L1 同步层** | 来源注册、抓取守卫、加锁、fetch、产出变更集 | 解析内容；感知文档语义 |
| **L2 摄取层** | 范围判定、解析、规范化、切片、版本证据抽取 | 直接访问远程；写知识库表 |
| **L3 知识层** | 实体持久化、去重、翻译关系、生命周期、tombstone | 感知具体解析器；感知索引实现 |
| **L4 索引层** | 构建关键词/符号/语义索引、原子发布、回滚 | 修改知识层事实 |
| **L5 服务层** | 统一检索契约、权限过滤、AI 证据包与自审查 | 直接拼 SQL；绕过仓储接口 |
| **L6 应用层** | 展示与交互 | 承载业务规则 |

### 2.2 依赖方向

严格自上而下单向依赖。**下层不得引用上层**，跨层调用必须经过相邻层契约。`domain` 与横切模块可被任意层引用，但其自身不得引用任何层。

## 3. 层间契约

契约以 JSON Schema 定义于 `schemas/`，是 Python 与 Node 的共同事实源。

### 3.1 L1 → L2：`ChangeSet`

```
ChangeSet {
  repo_path, source_id, old_commit|null, new_commit,
  trigger: manual|scheduled|webhook|initial,
  rules_fingerprint,                     # 规则集指纹，用于无变化短路
  changes: [ { status: A|M|D, path, old_blob|null, new_blob|null } ],
  rename_relations: [ { source_path, target_path, similarity, same_directory, confidence } ],
  stats, warnings
}
```

**不变式**：`changes` 中只允许 `A|M|D`；所有重命名已展开为 `D` + `A`，语义保存在 `rename_relations`（策略见 §4.7）。

### 3.2 L2 → L3：`ParseResult`

```
ParseResult {
  snapshot_id, source_id, parser_id, parser_version,
  records: [ Document | Chunk | Symbol | Relation | ConfigContext ],
  deferred: [ { item_id, reason } ],
  failures: [ { path, stage, reason, retryable } ],
  report: { counts, rates, profile_versions, elapsed }
}
```

**不变式**：每条 record 必带 `blob_oid`（或 `content_digest`）、`extraction_mode`、`confidence`；解析失败必进 `failures`，不得静默丢弃（DAT-010）。

**记录类别**：`documents`、`chunks`、`symbols`、`relations`、`configs`。
`configs` 承载工程配置上下文（项目、模块、API Level 证据），对应 DAT-006：
JSON5 作为上下文关联到所属工程与场景，默认不单独作为 Wiki 正文页面。
另有 `deferred` 用于可识别但本轮无法入库的输入（如扫描件），它不是失败，也不得静默丢弃。

#### 3.2.1 解析上下文的全局视图

`ParseContext` 除快照元信息与配置外，还提供本快照**全部文件的只读视图** `files`。

原因：路由模型规定“一个文件只交给一个解析器”，但工程关系（模块↔文件↔配置↔文档）
必须跨文件才能建立。把全局视图放在上下文而非放宽路由，可以在保持“谁负责产出记录”单一职责的
同时让解析器“看得见全局”。解析器仍不得读取上下文之外的任何全局状态（DAT-011）。

#### 3.2.2 关系端点使用自然键

`relations` 的 `source` 与 `target` MUST 使用**可读自然键**，不得使用哈希标识：

```
project:<repo_path>
module:<repo_path>#<module_root>
file:<repo_path>#<file_path>
sdk_module:<module_specifier>
local_module:<module_specifier>
symbol:<name>
```

注意 `file:` **必须带仓库路径**。示例工程间同名路径极其常见（如
`entry/src/main/ets/pages/Index.ets`），不限定仓库会让两个工程的同名文件指向同一端点，
进而产生相同的 `relation_id` 而在入库时相互覆盖。

理由：关系是跨记录引用，自然键使关系图可直接阅读与连接，无需额外查表；
且关系端点不再随标识哈希实现变化而变化。这是相对重构前脚本的**有意变更**：
旧实现使用 `project_id`/`module_id` 哈希作为端点，等价性验证时需先把旧标识映射回自然键再比对。

#### 3.2.3 跨快照的符号解析属于 L3

ArkTS 使用点不携带类型信息，`Foo()` 究竟是同工程组件还是 SDK API，只能靠名字匹配判断。
其中：

* **同快照内可判定**的（调用名命中本工程 `component` 符号）由 L2 直接产出
  `file_uses_local_component`，置信度 1.0；
* **需要跨快照才可判定**的（调用名可能命中 SDK 声明符号）**MUST NOT** 在 L2 解析：
  L2 的输入边界是单个快照，读取另一快照的解析产物会引入隐式执行顺序依赖，
  且使解析结果不再由本快照内容唯一决定（违反 DAT-011）。

因此 L2 产出**候选关系** `file_uses_symbol_candidate`（target 为 `symbol:<name>`，
`confidence = 0.0`，`resolution = "pending"`），由 L3 在装配时与符号索引对账：
命中 SDK 声明则升格为 `file_uses_sdk_symbol`（置信度 0.7，属名称推断而非类型解析），
未命中则保留为未解析证据并计入报告，**不得静默丢弃**（DAT-010）。

这是相对重构前脚本的**有意变更**：旧 `build_project_graph.py` 在解析阶段就读取
其他快照的 `symbols.jsonl` 完成了这次对账。等价性验证方式为：
对 L2 候选关系施加同一份 SDK 符号名集合，结果必须与旧产物逐条一致。

### 3.3 L3 → L4：`KnowledgeDelta`

```
KnowledgeDelta {
  release_base_id|null,
  upserts: { documents[], chunks[], symbols[], relations[] },
  tombstones: [ { document_id, last_revision_id, deleted_commit, deleted_at, reason } ],
  cluster_updates: [ ... ],
  affected_scope: { document_ids[], symbol_ids[] }
}
```

**不变式**：幂等，可重放；同一 delta 应用两次结果相同。

### 3.4 L4 → L5：`Release`

```
Release { release_id, parent_release_id, knowledge_digest, manifest_path, activated_at }
```

**不变式**：已发布内容不可变；激活为指针原子切换；回滚只改指针。

### 3.5 L5 → L6：`SearchResponse`

字段以 SRS **附录 F** 为准，文档搜索、场景检索、组件/规范检索、AI 工具调用**四入口共用同一契约**（SEA-014）。

契约的唯一定义处是 `service/contracts.py`，唯一装配处是 `SearchService._execute`。
四个公开方法全部委派给同一执行路径，入口之间只允许在**通道选择**与**入口特有附加字段**
（`missing_evidence_types`、`truncated`）上有差异。

这不是风格偏好：若允许每个入口各自装配契约，AC-SEA-11 要求的
「同一命中的 `document_id`/`revision_id`/`chunk_id` 一致」就只能靠测试去发现偏差；
共用执行路径使其**结构上无从偏离**。同理，检索后端只返回 `Candidate`（原始字段 + 通道 + 分数），
不得自行拼装契约字段，否则每加一个后端就多一份契约实现。

## 4. 横切规范

### 4.1 Schema（`schemas/`）

- 每类记录一个 JSON Schema，含 `$id` 与 `schemaVersion`
- Python 侧加载校验；Node 侧解析器输出前自校验
- **禁止**在代码中零散定义记录字段

### 4.2 标识规范（`identity.py`，唯一实现）

| ID | 构成 |
|---|---|
| `document_id` | `h("doc", repo_path, file_path)` |
| `revision_id` | `h("rev", document_id, blob_oid)` |
| `chunk_id` | `h("chunk", document_id, heading_path, chunk_index, normalized_text_hash)` |
| `symbol_id` | `h("sym", repo_path, file_path, qualified_or_parent, name, kind, occurrence_suffix)` |
| `relation_id` | `h("rel", kind, source, target)` |
| `snapshot_id` | `<source_id>__<commit[:12]>` 或 `<source_id>__<content_digest[:12]>` |

**强制规则**：

1. `h()` 的哈希输入为 `json.dumps(parts, ensure_ascii=True)`，**必须对未配对代理项等非法序列做确定性转义**。
2. 同一作用域内 `(标识键)` 重复时追加出现序号，保证重载与同名符号各自独立。
3. 入库层**必须**比对输入行数与落库行数，差额作为 `id_collisions` 指标上报，禁止依赖主键覆盖静默吞记录。

#### 4.2.1 未配对代理项的处理策略

上游 SDK 声明（如 UTF-16 `Char` 内建类型）含**未配对代理项**，它们不是合法的 UTF-8，
但**是真实存在且必须区分的标识符**。各层策略不同，且不可互换：

| 层 | 策略 | 理由 |
|---|---|---|
| 标识与指纹 | **原样参与哈希**（`ensure_ascii=True` 转义后再哈希） | 净化会让不同符号得到相同哈希，正是 DAT-023 要避免的碰撞 |
| 跨进程传输 | **原样传递**（`JSON.stringify` 自动转义，`json.loads` 精确还原） | 传输不得改变事实 |
| 解析缓存 | **原样保存**（`errors="surrogatepass"`） | 命中缓存与重新解析必须产生相同结果，否则增量不可信 |
| 产物落盘 | **逐条按需转义**（`json_line()`） | 保持中文可读紧凑，只对含代理项的记录退回 ASCII |
| 存储写入 | **净化为 U+FFFD 并计数** | SQLite TEXT 存不下；此时标识已算好，净化不影响区分度 |

关键约束：**净化只允许发生在存储边界**，且必须计数上报（DAT-010），不得静默丢弃整条记录。

### 4.3 配置（`config/` + `ConfigBundle`）

- 所有规则配置集中于 `config/*.json`，每个文件含 `*_version`
- `ConfigBundle` 统一加载并计算 `rules_fingerprint = h(全部配置内容)`
- 发布清单的版本区**由 ConfigBundle 自动生成**，禁止手工拼装
- 配置变更 → 指纹变化 → 触发受影响范围重建（GIT-005）

### 4.4 错误与重试

```
PipelineError { stage, item_id, reason, retryable, evidence }
```

- 单项失败不得中断批处理
- 失败写入 `failures.jsonl`
- 每个阶段提供 `--retry-from <failures.jsonl>` 入口（DAT-010）

### 4.5 日志与指标

- 结构化 JSONL 日志：`ts, level, stage, source_id, event, fields`
- 指标注册表覆盖 NFR-OBS-001~004：同步状态、检索时延分位、AI 指标、发布一致性
- **日志与指标不得包含敏感正文**（NFR-OBS-003）

### 4.6 并发与幂等

- 仓库级排他文件锁，锁名 `sync:<repo_path>`
- 任务携带 `idempotency_key = h(repo_path, target_ref, rules_fingerprint)`
- 同一 key 的重复任务直接返回既有结果（GIT-009）

### 4.7 重命名策略（`rename-policy-2.0.0`）

文档身份由 `repo_path + file_path` 决定，因此**任何路径变化必然产生新身份**。

1. git 判定的重命名**一律展开**为 `D`(旧路径) + `A`(新路径)
2. 另产出 `superseded_by` 关系，置信度 = `similarity/100`，跨目录再乘 `0.6`
3. 旧路径生成 tombstone，旧 `snapshot_url` 保持可解析并提示已移动

**理由**：相似度无法区分"真重命名"与"内容雷同的不同文档"（实测跨目录样本相似度 99%）。采用展开策略后，误判的最坏后果仅是一条低置信度关系，而 tombstone 与旧链接可解析性恒成立。

### 4.8 全局对账（`knowledge/reconcile.py`，`reconcile-1.0.0`）

去重簇与译文关系是**跨来源的全局事实**：一个文档属于哪个簇，取决于当时库里存在哪些同哈希文档。
它们不能在组装阶段按批次计算——增量批次只看得见本次变更的文件，算出的簇必然与全量不同，I3 直接失效。

因此职责划分为：

| 阶段 | 计算什么 | 输入范围 |
|---|---|---|
| `DeltaAssembler` | 逐文件的局部事实（文档、切片、符号、关系行） | 本批次 |
| `reconcile_store` | `dedup_clusters`、`dedup_members`、译文关系、`not_merged` 记录 | **写入后的全库** |

对账在 delta 落库之后运行，从 store 重新读取全量状态重算，并排除已墓碑化文档。
全量与增量走同一个 `reconcile_store`，这是 I3 成立的前提。

### 4.9 安全闸（`SafetyGate`）

统一实现并在摄取入口强制调用：路径穿越/符号链接逃逸/保留名、文件与解压体积上限、伪造扩展名、解析超时、敏感信息检测（NFR-SEC-005）、展示前净化（NFR-SEC-004）。

### 4.10 只读保证

- `data/` 与 `sync/mirrors` 的读取路径统一经 `ReadOnlyGuard`
- 写操作目标路径必须断言位于允许的写区之内
- 强制删除统一走 `rmtree_force`（Windows git 对象只读属性会使普通删除静默失败）

## 5. 运行时与进程边界

| 运行时 | 职责 | 交互方式 |
|---|---|---|
| Python 3.14 | 编排、摄取、知识、索引、服务 | 进程内 |
| Node 24 | **仅** TypeScript/ArkTS 语法解析 | **常驻子进程 + stdin/stdout JSON-lines 协议** |

**Node 解析服务协议**：

```
→ { "op": "parse", "job_id", "kind": "declaration|source", "path", "content_ref" }
← { "job_id", "ok", "records": [...], "diagnostics": {...}, "neutralization": {...} }
→ { "op": "shutdown" }
```

取代每文件拼命令行的方式，消除进程启动开销与参数拼接错误。

## 6. 目录结构

```
src/arkts_wiki/
  domain/            实体与值对象（纯数据，无 IO）
  identity.py        标识与哈希唯一实现
  errors.py          PipelineError 与重试语义
  logging_setup.py   结构化日志
  metrics.py         指标注册表
  locks.py           仓库级锁与幂等键
  safety.py          SafetyGate / ReadOnlyGuard
  analysis.py        文本分析管线（SEA-015，索引期与查询期唯一实现）
  config/            ConfigBundle
  sync/              L1：registry, orchestrator, changeset, git_client
  ingest/            L2：snapshot, cache, normalize, parsers/
    parsers/         markdown.py, pdf.py, json5_config.py, ts_adapter.py
  knowledge/         L3：store 接口, assembler, delta, reconcile, relations
  index/             L4：builder, release, backends/{sqlite,opensearch}
  service/           L5：contracts（附录 F 唯一定义）, search, evaluation, admin
  cli/               薄命令行入口
schemas/             JSON Schema 单一事实源
tools/arkts-parser/  Node 常驻解析服务
tests/               unit/ + fixtures/ + regression/
config/              版本化规则配置
```

## 7. 数据模型

P2 阶段按 SRS §9.1 **一次性建齐 23 张表**，M0 未使用的表保持空表，避免后续二次迁移。

| 层 | 表 |
|---|---|
| 来源与同步 | `repositories`、`baselines`、`source_snapshots`、`sync_runs`、`file_revisions` |
| 规则与合规 | `exclusions`、`dedup_clusters`、`dedup_members`、`license_policies`、`source_gaps` |
| 知识 | `documents`、`document_revisions`、`sections`、`chunks`、`symbols`、`relations`、`tombstones`、`manual_documents` |
| 运行与发布 | `ingestion_runs`、`index_releases` |
| 使用与治理 | `ai_drafts`、`ai_sessions`、`search_queries`、`feedback`、`audit_events`、`eval_sets`、`eval_runs` |

## 8. 存储后端映射

| 能力 | M0/M1 早期 | 生产（DEC-009） |
|---|---|---|
| 元数据 | SQLite | PostgreSQL |
| 关键词检索 | SQLite FTS5 trigram | OpenSearch（自定义分析器，SEA-015） |
| 符号检索 | SQLite 索引 | OpenSearch keyword + 精确匹配提升 |
| 语义检索 | 未启用 | OpenSearch kNN |

**约束**：上层只依赖 `KnowledgeStore` 与 `SearchBackend` 接口；后端切换不得改动 L2/L3/L5 代码。

### 8.1 M0 关键词后端的已知缺陷（SEA-005 / SEA-015）

`trigram` 分词器无法匹配长度不足 3 的串，而**汉语常用词大量为两字**。
查询词项在进入 MATCH 之前即被丢弃：M0 评测集关键词用例共 82 个词项，**被丢弃 28 个（34%）**。

| 查询 | 实际参与检索 |
|---|---|
| `Navigation 页面 跳转 传参` | `Navigation` |
| `Grid 网格 拖拽 排序` | `Grid` |

危害有两层。除召回失去区分度外，SEA-009 阈值使用同一套词项，
覆盖率只在幸存词项上计算而**虚高**，使阈值对中文查询形同虚设。

这不是可以在服务层绕过的问题——trigram 的最小匹配长度是后端固有属性。
修复需要 SEA-015 的中文分词器与自定义词典，归属 P5。
在此之前 `chunks.analyzer_profile_version` 保持为空是**准确的**：M0 索引侧确实没有词法分析。

### 8.2 排序（`retrieval-0.2.0-m0`）

主结果先按来源权威等级分档，档内保持召回通道原始顺序。

**为何分档而非加权求和**：加权需要标定系数，而当前只有机器构造的临时标注
（`annotation_status: provisional_machine`，按 §11 不得用于 P0 判定）。
在其上标定等于把过拟合固化进配置。分档只依赖 SEA-010 已明确的优先级次序，无需标定。

该规则的引入有实测依据：摄入 `arkui_specs_candidate`（候选，权威 C）与
`arkui_ace_engine_evidence`（实现证据）后，纯 BM25 让 C 档文档压过官方文档，
`scenario_m0` 的 Hit@3 从 0.9412 跌至 0.8235。缺陷此前一直存在，
只是未摄入低权威来源时**不可见**。分档后恢复至 0.9412。

## 9. 不变式与回归基准

| 不变式 | 判据 | 基准值 |
|---|---|---|
| **I1 可重复构建** | 同快照 + 同规则 + **同实现**重复全量构建，`knowledge_digest` 一致 | 运行时比对 |
| **I2 重构行为不变** | 重构前后 **内容指纹** `content_fingerprint` 一致 | `cc5099534c919f2edda527531235474b00a9a55246361d8f647d366fd8a5e99a` |
| **I3 增量等价** | 增量构建的 `content_digest` 等于同 commit 全量重建的 `content_digest`（见 9.2） | 运行时比对 |
| **I4 来源可追溯** | 每条主结果具备内部 `snapshot_url` 与明确定位 | 100% |
| **I5 证据区只读** | 流程前后 `data/` 的 `baseline_digest` 不变 | `9b4d8f11db7f62a81a96a4a2cca09b347ababdea914d8c7fa087c4fb493a19c1` |

### 9.1 为什么 I2 不使用 `knowledge_digest`

`knowledge_digest` 覆盖 `document_id`、`chunk_id`、`symbol_id` 等派生标识。
标识的哈希实现本身是可改进的（例如为消除未配对代理项造成的碰撞而改变序列化方式），
**标识变化并不等于行为变化**。若以 `knowledge_digest` 作为重构判据，会产生两种有害后果：

1. 正常的实现改进被误判为回归（假阳性）；
2. 为让摘要不变而被迫保留已知缺陷（用安全网锁死缺陷）。

### 9.2 为什么 I3 不使用 `knowledge_digest`

增量与全量在同一 commit 上**知识状态相同，但历史痕迹不同**：

| | 全量重建 | 增量构建 |
|---|---|---|
| 已删除文档 | 从未见过，库中无记录 | 见过，留有 `tombstones` 行 |
| 被重命名的旧路径 | 不存在 | 留有 `superseded_by` 关系 |

这些差异**是正确的**——增量本就应当记住删除与重命名，全量重建无从知道哪些文档曾经存在过。
若用覆盖全表的 `knowledge_digest` 判定 I3，等价性永远不成立，唯一的"修法"是让增量停止记录墓碑，
那会直接破坏 4.7 的重命名可追溯性。

因此 I3 采用 `content_digest`：**排除已墓碑化文档及其派生行、排除 `superseded_by` 关系**，
只比对"当前有效知识"。`knowledge_digest` 仍用于 I1（同一路径的可重复性，两侧历史痕迹本就相同）。

### 9.3 已关闭的一次性对照

重写期间用重构前的实现作为**差分探针**。它的价值从来不是"旧实现是对的"——
恰恰相反，对照过程证明旧实现漏了两个来源、漏了全部章节记录、
因 `file:` 自然键缺仓库前缀而静默丢弃 27 条关系。

价值在于：语料有 10,619 篇文档，**没有任何人会逐篇校对**。
重写上万行解析逻辑时，写坏的解析器会产出"看起来合理"的输出。
此时唯一能报警的，是存在**第二个独立实现**——它不需要正确，只需要不同。

两次对照均已完成并关闭：

| 对照 | 结论 | 关闭方式 |
|---|---|---|
| I2 解析行为 | 逐来源可比子集一致；差异均归因到旧实现的遗漏 | 基准改由新产物生成，旧摘要 `b913a057…` 降级为历史证据 |
| P4 检索行为 | 同一数据库上，主结果标识与顺序、阈值划分、逐用例与聚合指标**逐条一致**（8 项断言） | 旧脚本与对照测试已删除 |

**为什么删掉而不是留着**：一次性命题的归宿是文档，不是每天重跑的测试。
更重要的是，留着差分探针会持续诱导人拿旧系统当参照——
实际发生过一次：P4 基线里一度写出 `assert hit_at_5 <= LEGACY`，
字面意思是"不许优于旧系统"，与 9.1 反对的"用安全网锁死缺陷"是同一个错误。

此后所有基准均为**自指**：I1、I3、I5 比对自身两次运行，
I2 与检索基线锁定当前产物，改动须提升相应版本号并重新锁定。

因此 I2 采用 `arkts_wiki.verification` 的**内容指纹**：只覆盖解析行为的直接产物
（内容哈希、切分边界、定位区间、符号事实、关系事实），**不含任何派生标识、时间戳与环境信息**。

指纹分类别摘要，便于在不一致时直接定位到是文档、切片、符号还是关系发生了变化：

| 类别 | 基准摘要 | 记录数 |
|---|---|---:|
| documents | `109d48588888da07…` | 10,619 |
| chunks | `0b3735b25e4b4212…` | 164,631 |
| symbols | `ab34f9a8d3b196a2…` | 26,259 |
| relations | `540c2b49c1640f72…` | 3,520 |

基准由**新实现的全量产物**生成（`work/parsed/`，见 `tests/regression/test_behavior_fingerprint.py`）。
重构前旧脚本的指纹 `b913a057…`（9,760 / 143,912 / 26,184 / 2,593）保留为历史证据但不再参与断言：
新实现覆盖了旧脚本遗漏的两个来源、示例工程 Markdown、空存根文档，以及 9 条因
`file:` 自然键缺少仓库前缀而被静默丢弃的关系。等价性已在**逐来源可比子集**上验证。

变更指纹参与字段集合必须提升 `FINGERPRINT_VERSION` 并重新确立基准。

## 10. 实施阶段与完成判据

| 阶段 | 内容 | 完成判据 | 状态 |
|---|---|---|---|
| **P0 地基** | schemas、identity、errors、logging、metrics、locks、safety、ConfigBundle、测试骨架 | 5 类现有解析产物通过 schema 校验；identity 单测覆盖代理项/重载/碰撞；`pytest` 可运行 | 已完成 |
| **P1 摄取重构** | 解析器收编为 ParserRegistry；Node 转常驻协议；ParseCache | **I2 成立**（内容指纹逐位不变）；解析耗时不劣于当前 | 已完成 |
| **P2 知识层与存储** | KnowledgeStore 接口 + SQLite 实现 + 23 表 + lifecycle/tombstone | **I2 成立**；删库后可从中间产物重建 | 已完成 |
| **P3 增量链路** | SyncOrchestrator、ChangeSet、增量组装、锁与幂等 | **I3 成立**；夹具覆盖 AC-GIT-02/03/13 | 已完成 |
| **P4 服务层** | SearchService（附录 F 契约）+ AdminService + FastAPI 薄封装 | 契约测试通过；四入口同契约；评测集经服务层回放分数不变 | 进行中 |
| **P5 索引后端** | OpenSearch 后端 + 语义通道 | 双后端同评测集分数可比；SEA-015 分析器落地 | 未开始 |
| **P6 应用层** | Web UI（附录 C）+ AI 助手（§8.7） | SRS 对应验收用例 | 未开始 |

## 11. 已确认决策（ADR 摘要）

| ID | 决策 | 理由 |
|---|---|---|
| ADR-001 | 现有 12 个脚本全部收编进 `src/arkts_wiki/` 包 | 消除路径约定耦合、schema 分散、标识多实现 |
| ADR-002 | Node 解析器改为常驻 JSON-lines 子进程 | 消除进程启动开销与命令行拼接错误 |
| ADR-003 | P2 只做 SQLite 实现 + 仓储接口，P5 再上 OpenSearch | 先立接口后换实现，避免早期引入运维依赖 |
| ADR-004 | P4 做 SearchService 库 + FastAPI 薄封装，不含 UI | AI 与 UI 都依赖统一契约，需先于两者存在 |
| ADR-005 | P2 一次性建齐 23 张表 | 避免二次迁移；空表成本可忽略 |
| ADR-006 | 重命名一律展开为删除加新增，另记 `superseded_by` 关系 | 相似度无法区分重命名与内容雷同 |
| ADR-007 | 增量差异基于 `refs/wiki/prev` 固定而非完整历史 | 已验证浅克隆下分类与完整历史一致，避免全量 unshallow 的网络与磁盘代价 |

## 12. 现有资产迁移对照

迁移已全部完成。旧脚本（`scripts/`）、旧解析器（`tools/decl-parser/`）与旧产物（`work_legacy/`）
已于对照关闭后删除，详见 §9.3。本表保留为去向索引。

| 原脚本 | 去向 |
|---|---|
| `baseline_audit.py` | `sync/baseline.py`（保留只读约束与口径） |
| `build_mirrors.py` | `sync/mirror.py` |
| `migrate_rules.py` | `knowledge/rules_migration.py`（一次性，保留） |
| `extract_snapshot.py` | `ingest/snapshot.py`（合并 git/file 两条重复路径） |
| `parse_markdown.py` / `parse_pdf.py` | `ingest/parsers/markdown.py` / `pdf.py` |
| `tools/decl-parser/parse*.mjs` | `tools/arkts-parser/`（常驻服务） |
| `build_project_graph.py` | `ingest/parsers/json5_config.py`（结构关系）+ `ingest/parsers/typescript.py`（引用关系）+ `knowledge/relations.py`（跨快照符号对账，见 §3.2.3） |
| `build_release.py` | 拆为 `knowledge/store`、`index/builder`、`index/release` |
| `search.py` | `index/backends/sqlite.py`（召回）+ `service/search.py`（排序与契约）+ `cli/` |
| `run_eval.py` | `service/evaluation.py` + `cli/evaluate.py` |
| `make_git_fixture.py` | `tests/fixtures/git_fixture.py` |

**迁移原则**：先建新结构并让新旧并存，以 I2 证明等价后再删除旧脚本；不允许"边搬边改行为"。
对照一旦完成即关闭并删除探针——留着它会持续诱导人拿旧系统当质量目标（§9.3）。
