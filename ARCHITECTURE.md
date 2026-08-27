# ArkTS 开发者 Wiki 系统架构说明书

| 项目 | 内容 |
|---|---|
| 文档编号 | ARKTS-WIKI-ARCH |
| 版本 | 1.4 |
| 状态 | 已确立；P4 服务层已交付，通用检索契约为 2.1，文档结果按 `document_id` 折叠 |
| 日期 | 2026-08-12 |
| 上位文档 | `ARKTS_WIKI_SRS.md` v2.0（需求与验收标准） |
| 适用范围 | 本文规定系统分层、契约、横切规范与实施阶段。**实施必须遵循本文；如需偏离，先修订本文再改代码。** |

## 1. 架构目标与约束

### 1.1 目标

1. **可重建**：任何派生层可从原始证据 + 版本化规则完整重建（DAT-001、NFR-REL-002）。
2. **可增量**：变更处理代价与变更量成正比，而非与语料规模成正比（NFR-PERF-003）。
3. **可替换**：存储后端、解析器、检索后端可替换而不影响上层（DEC-006、DEC-009）。
4. **可验证**：每层有明确契约与不变式，重构不改变行为可被机器证明。
5. **可追溯**：任何一条可展示知识都能定位到来源、版本与位置（SEA-007）。
6. **职责清晰**：SearchService 只负责通用检索，AIService 负责自主理解需求、按需检索、汇总内容并结合自身理解生成建议报告；AI 不直接访问索引后端。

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
- 不建设独立开发场景搜索页面、服务、索引或 API；“开发问题”是 AI 输入与评测类型，不是检索后端类型

## 2. 分层与职责

```mermaid
flowchart TB
    subgraph L0["L0 来源层（只读）"]
        A1["data/ 证据区"]
        A2["sync/mirrors 裸镜像（M1 仅作 Frozen-regression 只读资产；V1 才作远程运行资产）"]
    end
    subgraph L1["L1 同步层"]
        B1["SourceRegistry（M1 冻结来源登记 / V1 远程配置）"]
        B2["SyncOrchestrator（本地核心冻结）"]
        B3["ChangeSetBuilder（本地核心冻结）"]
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
    F3 -->|"仅通过版本化通用检索契约"| F1
```

### 2.1 各层职责与禁止事项

| 层 | 职责 | 禁止 |
|---|---|---|
| **L0 来源层** | 保存只读证据区；M1 中裸镜像只供 Frozen-regression/本地读取，V1 才进入远程同步运行链路 | 任何写入 `data/`；M1 修改、修复或远程更新裸镜像；执行来源仓库脚本或 hook |
| **L1 同步层** | M1 只使用冻结来源登记并保留本地差异、加锁和变更集回归资产；V1 才启用远程抓取守卫、fetch、调度与状态管理 | M1 发起远程 clone/fetch/pull 或提供远程运行入口；解析内容；感知文档语义 |
| **L2 摄取层** | 范围判定、解析、规范化、切片、版本证据抽取 | 直接访问远程；写知识库表 |
| **L3 知识层** | 实体持久化、去重、翻译关系、生命周期、tombstone | 感知具体解析器；感知索引实现 |
| **L4 索引层** | 构建关键词/符号/语义索引、原子发布、回滚 | 修改知识层事实 |
| **L5 服务层** | SearchService 负责统一通用检索契约、权限过滤、召回与排序；AIService 负责自主理解需求、按需澄清与检索、内容汇总和建议报告生成 | 直接拼 SQL；绕过仓储/检索接口；AIService 直接访问 SearchBackend 或独立维护场景索引 |
| **L6 应用层** | 展示与交互 | 承载业务规则 |

### 2.2 依赖方向

严格自上而下单向依赖。**下层不得引用上层**，跨层调用必须经过相邻层契约。纯值对象与 `identity/errors/logging/metrics/locks/safety` 等横切模块可被各层引用，但其自身不得反向引用具体层实现。

## 3. 层间契约

`ChangeSet`、`ParseResult`、`KnowledgeDelta`、`Release` 等内部层间契约的规范语义由本章对应小节定义；SRS 附录 F 是 `SearchResponse`/`SearchCapabilities` 的规范语义源，附录 G 只规定 AI 流式输出的最小外壳与服务错误，不规定模型内部工作流或报告模板。跨运行时协议与对外 HTTP 契约必须在 `schemas/` 提供版本化 JSON Schema；Python 内部以对应值对象/数据类作为可执行表示，并通过契约测试保证与规范语义和 Schema 一致。运行时装配代码不得成为另一套规范语义源。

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

`trigger` 中的 `scheduled` 与 `webhook` 是为 V1 预留的跨版本枚举值，不代表 M1 存在相应入口。M1 仅允许 Frozen-regression/本地回归路径产生 `initial` 或 `manual`，不得据此实现或验收远程调度、Webhook、clone/fetch/pull。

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

字段规范语义以 SRS **附录 F** 为准，M1 当前目标版本为 `search-contract-2.1.0`。文档搜索、组件/规范视图和 AI 内部工具是同一 SearchService 的不同调用方或查询模式，共用同一 `SearchResponse` 契约（SEA-014）。

Python 可执行表示集中在 `service/contracts.py`，唯一装配处是 `SearchService._execute`；对外发布的版本化 JSON Schema 位于 `schemas/search_response-2.1.0.schema.json`、`schemas/search_capabilities-1.0.0.schema.json` 与 `schemas/search_error-1.0.0.schema.json`，由 `tests/unit/test_search_contract_schema.py` 逐字段校验数据类、Schema 与 SRS 附录 F 三者一致。
公开调用方法全部委派给同一执行路径，差异只能体现在查询模式、过滤条件、召回通道与最终结果粒度；不得存在独立场景检索执行路径、索引或响应字段集。公开 `/v1/search` 与 `document_search` 固定为文档粒度，AIService 的 `ai_search` 使用证据切片粒度以保留跨章节上下文；该开关是内部方法参数，不能由 HTTP 或可伪造的 `caller` 值控制。两种模式的确定性 `query_id` 纳入粒度，避免不同结果集共用回放标识。`missing_evidence_types` 不属于通用检索响应。调用方身份不属于响应字段，只作为诊断写入 `search_queries.entry_type`。SEA-009 的探索性区域由 `exploratory[]` 承载：元素结构与 `results[]` 相同，但不计入 `returned`/`eligible_observed`/`has_more`，也不得用于证明存在第 K+1 条。普通 Top-K 只由 `requested_limit/returned/has_more` 表达；硬上限、可返回部分结果的超时、部分通道失败或响应保护导致单轮结果不完整时设置 `service_truncated/service_truncation_reason`。AIService 可据此自主继续检索、改写查询或在报告中说明局限，架构不规定固定映射或停止算法。

`SearchResponse` 同时引用与当前 `index_release_id` 绑定的 `search-capabilities-1.0.0`。能力声明至少包含可用通道，以及过滤字段的操作符、未知值策略、适用性规则版本、覆盖分子/分母、实测覆盖率、冻结门槛和启用状态；平台、API Level、ArkTS 版本、语言、文档类型、来源等级、生命周期是 M1 必备过滤能力，SDK/发布时间按 SRS SEA-004 的 95% 门槛启用。Web UI、AIService 与服务端校验读取同一份声明，不支持能力必须显式拒绝或返回可审计降级标记。

能力声明由 L4 `IndexBuilder` 在构建期计算并冻结进 `work/releases/<index_release_id>/capabilities.json`，`SearchService` 只读取与校验。服务启动时实时计算会让同一个 release 在两台机器上对外承诺不同的能力。冻结声明与当前挂载后端的能力取交集后才对外公开——声明可能领先于后端，承诺一个必然失败的通道比不承诺更糟。

P4 已完成由 `search-contract-1.0.0` 到 `search-contract-2.0.0` 的历史升级：`scenario_search`、`ENTRY_SCENARIO` 与固定 `missing_evidence_types` 已移除，导出、契约测试与评测回放同步更新；不存在独立场景 HTTP 路由，P6 AI 只能调用保留的通用检索路径。当前 `search-contract-2.1.0` 在此基础上新增 `document_match_count`，并把文档类用户可见结果、Top-K 与 K+1 探测收口为 `document_id` 级；符号结果仍按 `symbol_id` 独立展示。AI 内部证据模式仍返回同契约的切片级命中，以免文档折叠丢失同一文章内其它相关章节。

这不是风格偏好：若允许每个入口各自装配契约，AC-SEA-11 要求的
「同一命中的 `document_id`/`revision_id`/`chunk_id` 一致」就只能靠测试去发现偏差；
共用执行路径使其**结构上无从偏离**。同理，检索后端只返回 `Candidate`（原始字段 + 通道 + 分数），
不得自行拼装契约字段，否则每加一个后端就多一份契约实现。

### 3.6 L5 → L6：AIService 与最小响应外壳

本节不改变现有分层，只放宽 AIService 的内部执行约束。AIService 接收问题、会话上下文和用户材料，由 Opus 自主决定如何理解需求、何时澄清、如何改写或拆分查询、调用几轮 SearchService 以及何时停止；`StructuredProblem`、`QueryPlan`、`SearchRound`、`EvidenceBundle` 等名称可作为实现期诊断对象，但不是每次请求必填的固定流水线，也不是跨层公共契约。

```text
AIRequest { question, user_material_refs, conversation_context }
    ↓
AIService / Opus 自主处理
    ↔ SearchService（零个或多个中间动作；需要 Wiki 依据时必须通过此路径）
    ↔ 按需向用户澄清
    ↓
AIResponse { contract_version, content, citations[]?, follow_up_questions[]?,
             notices[]?, request_id, diagnostics? }

认证/授权、配额、策略、模型/服务不可用或内部故障
    → ErrorResponse { contract_version, error_code, http_status, message,
                      retryable, retry_after, request_id }
```

Python 的薄传输外壳可集中在 `service/ai_contracts.py`（P6 新增），规范语义以 SRS **附录 G** 为准。`content` 是结构自适应的建议报告正文；其他正文章节和内部工作记录不进入强类型公共契约。

**仅保留以下不变式**：
1. AIService 获取 Wiki 内容时只能调用 SearchService，不得直接访问 `SearchBackend`、索引或数据库，也不得恢复独立场景检索路径。
2. Opus 可在资源上限内自主搜索、澄清、改写、合并和停止；架构不规定固定先后顺序、轮次数、证据类型清单、置信度枚举或状态转换。
3. 与问题有关的关键 API、错误码、版本、日志和代码标识符不得在改写中被错误替换；用户事实、检索事实、AI 综合与未确认假设不得相互伪装。
4. 形成建议报告时，应汇总实际使用的检索内容并结合 AI 自身理解；结构按问题需要调整，引用 Wiki 内容时保留可点击来源，重要局限或冲突应向用户说明。仅为获取关键上下文而澄清时，可以先返回问题而不强行生成报告。
5. 权限、许可、隐私、提示注入防护、禁止未授权写操作和资源硬上限继续执行。系统故障使用 `ErrorResponse`，不得伪装成正常报告。
6. 未保存会话只保留完成请求所需的隔离临时状态。用户显式保存草稿时写入原始请求、最终报告、实际引用的稳定来源与知识快照、模型/提示版本和时间；完整查询过程仅为可选诊断数据，不保存模型内部思维过程。

### 3.6.1 不变式的落地方式（P6）

上述不变式均**结构性**实现，不靠提示词请模型配合。提示词只能影响模型意愿，而安全边界不能建立在意愿上。

| 不变式 | 机制 | 为何不能只靠提示词 |
|---|---|---|
| 只能调用 SearchService | 工具白名单硬编码为单一的 `wiki_search`，其它名字直接拒绝并计入 `diagnostics.rejected_tool_calls` | 白名单若可配置，改一行 JSON 就给模型开了权限 |
| 文档内容不可信（AIA-007） | 每请求随机 nonce 作分隔符，检索结果与用户材料一律包在 nonce 块内，正文里回显的 nonce 会被拆掉 | 固定分隔符会被语料里真实出现的字面值撞上，等于让文档自己越狱 |
| 不伪造来源（§11.2 为 0） | 模型只能写编号，编号到事实的映射由服务持有；无对应命中的编号在装配阶段剔除并记入 `notices[]`，保留的编号重新连续编号 | 模型写出的引用只是字符串，不是事实；原样透出就是把幻觉当来源 |
| 资源上限（AIA-019） | 检索次数、轮次、总时长三道闸；触顶写入 `notices[]` | 静默截断会让用户以为 AI 已经查全了 |
| 默认不落库（AIA-009） | `stream()`/`ask()` 不写库；`save_draft()` 是唯一写入点，`review_status` 固定为 `unreviewed` | 服务端缓存待保存回答等于已经落库 |

模型提供方本期只支持 DeepSeek（`service/deepseek.py`），**不建通用多模型框架**：抽象层要靠两个以上真实实现才能验证，只有一个实现时它只会把该实现的形状固化成「通用」接口，将来换模型照样要重写。换模型时替换该文件。

`config/ai.json` **不参与** `rules_fingerprint`：它不影响任何派生产物，算进去会让调一个 AI 超时就触发全量重摄取与重嵌入（实测约 1 小时）；它仍登记在册并进入发布清单，可追溯性不受影响。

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

下列先列**当前实际存在**的主要目录，再单列规划项，避免把目标结构误读成已交付资产。

```
src/arkts_wiki/                         当前
  analysis.py, identity.py              文本分析、标识与哈希
  values.py                             跨层共享纯值对象（Locator / Timestamps）
  errors.py, logging_setup.py           错误与结构化日志
  metrics.py, locks.py, safety.py        指标、锁与只读/安全守卫
  config/                               ConfigBundle
  sync/                                 changeset.py, gitmirror.py, orchestrator.py
                                        （仅本地差异与只读镜像抽象，不含远程 clone/fetch）
  ingest/                               snapshot.py, cache.py, pipeline.py, incremental.py 等
    parsers/                            markdown.py, pdf.py, json5_config.py, typescript.py
  knowledge/                            schema.sql, store.py, writer.py, assembler.py,
                                        delta.py, reconcile.py, relations.py
  index/                                builder.py（发布级派生资产与能力冻结）、
                                        facets.py、platforms.py、embeddings.py、
                                        opensearch_index.py
    backends/                           base.py（search-backend-2.1.0）、sqlite.py、
                                        opensearch.py
  service/                              contracts.py, capabilities.py, search_errors.py,
                                        search.py, relevance.py, fusion.py, rerank.py,
                                        query_log.py, evaluation.py, admin.py,
                                        library.py, catalog.py, manual.py,
                                        ai.py, ai_contracts.py, deepseek.py,
                                        http.py（FastAPI 薄封装）
  cli/                                  ingest.py, evaluate.py, release.py, serve.py,
                                        ask.py, govern.py, common.py
schemas/                                内部记录 Schema：change_set/chunk/document/relation/symbol；
                                        对外契约 Schema：search_response-2.1.0、
                                        search_capabilities-1.0.0、search_error-1.0.0、
                                        ai_response-1.0.0、ai_error-1.0.0；
                                        openapi.json（由 cli/serve.py --export-openapi 生成）
work/releases/<index_release_id>/       发布资产：facets.db（过滤 facet + 分析后倒排）、
                                        vectors.npy + vector_ids.json（语义通道）、
                                        capabilities.json、manifest.json
tools/arkts-parser/                     当前 Node 常驻解析服务
tests/                                  当前 unit/fakes/fixtures/regression 测试资产
config/                                 当前版本化规则配置（含 search_capabilities.json、
                                        term_dictionary.json、ai.json、manual_spaces.json）
docker-compose.opensearch.yml           P5 本地 OpenSearch（开发与评测用，非生产部署）
README.md                               项目现状、运行方式与已知阻塞项
HANDOFF_FRONTEND.md                     L6 前端交接说明与构建提示词
```

明确的后续新增只有：L6 Web UI（附录 C）。P6 的 L5 部分已落地为 `service/ai.py`、`service/ai_contracts.py`、`service/deepseek.py`、`cli/ask.py` 与 `config/ai.json`。V1 的远程 registry/client、clone/fetch、调度、Webhook 与镜像修复路径须在 V1 设计时确定，当前不存在对应运行文件，也不得作为解冻 P3 的指令。

## 7. 数据模型

P2 阶段已按 `src/arkts_wiki/knowledge/schema.sql` 建立 **32 张普通表 + 2 张 FTS5 虚表**，并与 SRS §9.1 的逻辑实体映射。本次 AI/检索职责调整复用现有 `ai_drafts.evidence_json`、`ai_sessions.budget_used_json/self_check_json` 和 `search_queries` 扩展字段，不要求 P2 schema 迁移；AI 的自主工作记录不要求拆成强类型表。

| 层 | 表 |
|---|---|
| Schema 与配置档案 | `schema_meta`、`chunking_profiles`、`analyzer_profiles`、`release_profiles` |
| 来源与同步 | `repositories`、`baselines`、`source_snapshots`、`sync_runs`、`file_revisions` |
| 规则与合规 | `exclusions`、`dedup_clusters`、`dedup_members`、`dedup_not_merged`、`license_policies`、`source_gaps` |
| 知识 | `documents`、`document_revisions`、`sections`、`chunks`、`symbols`、`relations`、`tombstones`、`manual_documents` |
| 运行与发布 | `ingestion_runs`、`index_releases` |
| 使用与治理 | `ai_drafts`、`ai_sessions`、`search_queries`、`feedback`、`audit_events`、`eval_sets`、`eval_runs` |
| FTS5 虚表 | `chunks_fts`、`symbols_fts` |

AI 持久化边界如下：未保存会话只在隔离临时存储中保留完成请求所需状态；`ai_sessions` 记录会话引用、资源用量和保留期。用户显式保存后，原始请求与最终建议报告写入 `ai_drafts`，实际引用的稳定来源、知识快照/修订和必要生成元数据可写入 `evidence_json`；查询轮次、分数和停止原因仅在启用诊断且符合保留策略时可选记录，`search_queries` 仍只保存查询指纹与诊断元数据，不保存敏感查询正文。因此无需重开 P2 schema。

## 8. 存储后端映射

| 能力 | M0/M1 早期 | 生产（DEC-009） |
|---|---|---|
| 元数据 | SQLite | PostgreSQL |
| 关键词检索 | SQLite FTS5 trigram | OpenSearch（自定义分析器，SEA-015） |
| 符号检索 | SQLite 索引 | OpenSearch keyword + 精确匹配提升 |
| 语义检索 | 未启用 | OpenSearch kNN |

P4 已把 `search-backend-1.0.0` 升级并冻结为 `search-backend-2.0.0`（实现见 `index/backends/base.py`），P5 才实现新后端。v2 的最小形状为：

```text
SearchBackend.capabilities() -> BackendCapabilities
  { backend_contract_version, supported_channels[],
    filters[{ field, operators[], unknown_policy }], max_limit,
    score_semantics_by_channel, native_fusion_profiles[] }

SearchBackend.search(CandidateRequest) -> CandidatePage
  CandidateRequest { index_release_id, query, exact_anchors[], channels[], filters[], limit,
                     execution_mode: per_channel|native_hybrid, cursor|null }

  CandidateBase {
    result_kind: chunk|symbol, primary_id, recall_channels[],
    channel_scores[{ channel, raw_score, score_semantics }],
    native_fusion_score|null, native_fusion_profile|null,
    title, section_path, snippet, highlights[], locator,
    source_id, source_kind, repo_path, file_path, manual_revision,
    authority_level, lifecycle_state, license_status,
    platforms[], api_level_range, arkts_language_version, sdk_version, corpus_dialect,
    version_status, version_evidence, arkts_language_version_evidence,
    doc_type, language, translation_of,
    dedup_cluster_id, is_primary, snapshot_url,
    upstream_url, upstream_url_status, source_commit,
    source_commit_committed_at, timestamps
  }
  ChunkCandidate extends CandidateBase {
    result_kind: chunk, primary_id == chunk_id,
    document_id!, revision_id!, chunk_id!, symbol_id: null
  }
  SymbolCandidate extends CandidateBase {
    result_kind: symbol, primary_id == symbol_id, symbol_id!, chunk_id|null,
    document_id/revision_id: jointly present or jointly null,
    symbol_name!, symbol_kind!, signature, runtime_flavor,
    extraction_mode!, symbol_confidence!
  }

  CandidatePage {
    candidates[], observed_candidates,
    total_candidates|null, total_candidates_relation: eq|gte|unknown,
    backend_has_more: true|false|null, next_cursor|null,
    service_truncated,
    service_truncation_reason: null|backend_hard_limit|timeout|
                               partial_channel_failure|response_size_guard
  }
```

候选事实是上述冻结的强类型投影，不允许再用无类型 `fields` 让不同后端自行解释；条件必填/空值规则与 SRS 附录 F 一致。`recall_channels[]` 必须列出该候选实际参与的全部通道；原生混合结果必须同时给出版本化 `native_fusion_profile`，不得把融合分数伪装成某一单通道原始分数。

`CandidatePage.observed_candidates` 必须等于本页实际候选数；它与后端总数只属于受限内部诊断，SearchService 必须先执行当前用户权限与许可闸门，再计算附录 F 对外的 `observed_candidates/eligible_observed/total_candidates`，不得泄露权限前计数。`total_candidates_relation` 的 `eq/gte/unknown` 与附录 F 同义，`unknown` 时总数必须为 `null`。`backend_has_more=true` 时 `next_cursor` 必填，SearchService 必须用同一请求与该不透明游标续取；`backend_has_more=false` 仅在后端证明候选耗尽时合法且 `next_cursor=null`；结果受限且无法证明时两者都必须为 `null`，不得伪报无更多候选。游标必须绑定 `index_release_id`、查询指纹、过滤器和通道集合，不得跨发布或请求复用。SearchService 按需继续取页，直到找到第 K+1 个经阈值、文档折叠与 `dedup_cluster_id` 折叠后的可展示主结果，或证明候选耗尽；同一文档的其它切片不构成新的 Top-K 结果，空簇按类型主键视为独立簇，同簇镜像/历史版本仅供展开。硬上限、可返回部分结果的超时或部分通道失败才映射为 `service_truncated`。

`SearchService` 从绑定 `index_release_id` 的冻结能力矩阵读取覆盖统计与启用状态，再与后端能力、服务层阈值/重排能力合成为附录 F 的 `SearchCapabilities`；它唯一负责按冻结口径归一、跨通道/轮次合并、重排和 `SearchResponse` 装配。P4 契约测试必须用关键词、符号、仅向量和原生混合四种伪后端验证：替换实现只改变装配/配置，不修改 SearchService 控制流；不支持通道或过滤操作符时返回附录 F `search-error-contract-1.0.0` 的 `unsupported_search_capability`，或成功响应中的明确 `degradation_notices[]`，不得静默忽略。普通 `limit` 只影响 `has_more`，不得伪装成 `service_truncated`。

**约束**：上层只依赖 `KnowledgeStore` 与冻结后的 `SearchBackend v2` 接口；P4 完成后，P5 的后端切换不得改动 L2/L3/L5 代码。

### 8.0 派生检索字段的落点（SEA-004）

附录 F 要求的平台、来源类型与发布时间在 P2 事实里没有对应列。SEA-004 只允许「从现有 P2 知识事实派生过滤字段并重建派生检索索引」，因此：

* `IndexBuilder` 在构建期把派生字段写入发布级 sidecar `work/releases/<id>/facets.db`，知识库保持只读、不新增事实表；
* `PlatformApplicabilityResolver`（版本化）综合 `corpus_dialect`、已批准的仓库/路径分类规则与符号的 `is_crossplatform` 推导 `platforms[]`，并保留推导依据；无证据时判 `unknown`。`repositories.platform` 记录的是代码托管平台，禁止参与推导；`syscap` 约束设备能力而非目标平台，只记入依据；
* 同一次构建还产出 **SEA-015 的分析后倒排**（`chunk_terms_fts` / `symbol_terms_fts`）与可选的**语义向量**（`vectors.npy` + `vector_ids.json`）；
* 后端未挂载 sidecar 时，`capabilities()` 必须如实缩减。声明一个实际不生效的过滤器比明确不支持危险得多；同理，没有向量文件就不声明 `vector` 通道。

`IndexBuilder` 同时执行 §9.2 的条件必填矩阵。来源类型的发布必填条件为：

| `source_kind` | 必填来源事实 | 必须为空/不适用的事实 |
|---|---|---|
| `git` | 已解析的上游 URL、固定 commit、commit 时间、`fetched_at` | 人工 revision/编辑时间 |
| `file_external` | 经附件 SHA-256 验证的官方单文件下载 URL、`fetched_at` | Git commit 与人工 revision/编辑时间 |
| `manual_external` | 已解析的原始 URL、人工 revision、编辑时间 | Git commit；未实际抓取时 `fetched_at` 不适用 |
| `manual_internal` | 人工 revision、编辑时间 | 上游 URL、Git commit、`fetched_at` |
| `ai_draft` | 生成时间与模型/提示/证据 revision（正式发布另需审批） | Git/人工字段均不适用 |

摄取清单中历史的 `source_kind=file` 只表示文件读取介质；它在来源契约和派生索引中建模为 `file_external`，不得伪装成 `manual_external`。符号不一定有可联接的 `documents` 行，因此符号索引必须通过 `symbols.snapshot_id` 连接 `source_snapshots`，再与符号/文档字段 `COALESCE`。

`arkts-wiki-repair-provenance` 只允许从已登记来源、冻结 `snapshot.json`/`files.jsonl`、本地 Git mirror 或冻结外部文件中可交叉验证的事实生成修复计划。`file_external` 必须同时满足“批准配置的逐附件 SHA-256 = `files.jsonl.blob_oid` = `data/` 冻结原文件 SHA-256”，再从固定 release tag 和 URL 编码后的文件路径生成单附件下载 URL；release 列表页不得代替文件链接。命令默认使用 SQLite `mode=ro` dry-run；只有显式 `--apply` 才先创建在线备份，然后在单一事务中 CAS 复核计划、回填 `source_snapshots/documents/symbols` 并写一条审计事件。未知来源或已有值与证据冲突时必须拒绝；正文、稳定 ID、发布指针和索引资产不在其写入范围。

本修复代码可用不等于实际数据库已修复：本版架构文档未记录对 `work/knowledge.db` 执行 `--apply` 的审计证据。在操作员审阅 dry-run、执行修复并重建派生索引之前，历史库仍可因 MAN-006 来源字段缺失而 `validation_passed=false`。此处“重建”仅指从已有知识事实重生成派生检索资产，不重新摄取或改写文档。

关键词、符号和语义是统一通用检索内部召回通道。P5 可以替换或组合后端，但不得为开发问题另建场景专用索引；AIService 在 P5 真正混合召回完成前可分别发起关键词与符号查询并自主综合结果，后端支持向量通道后仍调用同一 SearchService 契约。

### 8.1 文本分析管线（SEA-015，P5 落地）

**M0 的状态**：`trigram` 分词器无法匹配长度不足 3 的串，而**汉语常用词大量为两字**。
查询词项在进入 MATCH 之前即被丢弃：M0 评测集关键词用例共 82 个词项，**被丢弃 28 个（34%）**。

| 查询 | 实际参与检索 |
|---|---|
| `Navigation 页面 跳转 传参` | `Navigation` |
| `Grid 网格 拖拽 排序` | `Grid` |

危害有两层。除召回失去区分度外，SEA-009 阈值使用同一套词项，
覆盖率只在幸存词项上计算而**虚高**，使阈值对中文查询形同虚设。

**P5 的修复**：`arkts_wiki.analysis` 提供唯一的版本化分析器，索引期由 `IndexBuilder` 调用、
查询期由检索后端调用，共用同一实例与同一词典版本（这正是 SEA-015 的字面要求）。管线顺序本身是规范的一部分：

1. NFKC 归一（全半角与兼容字形）；
2. **整体 token 保护**——装饰器 `@State`、包名 `@ohos.arkui.UIContext`、十六进制、
   版本号 `5.0.5(17)`、错误码先被整体摘出。必须在分词之前，否则任何分词器都会把它们打碎；
3. 代码标识符驼峰/下划线拆分且**保留原形**（拆分必须在 casefold 之前，否则驼峰边界已被抹掉）；
4. jieba 固定版本 + 版本化术语词典，`HMM=False`；
5. casefold。

分析产物写入发布 sidecar 的 FTS 表，其 tokenizer 登记了 `@._$()-` 为 token 字符——
否则 FTS5 会把上一步刚保护好的整体 token 再切一遍。

随之取消两条 trigram 补偿规则：**丢弃长度不足 3 的词项**与**多短语 AND 组合**。
MATCH 改为 OR 组合，由 BM25 与 SEA-009 阈值定夺。sidecar 缺失时仍可退回 trigram，
此时 `release_info()` 会标 `analyzed=false`，上述缺陷原样存在。

`chunks.analyzer_profile_version` 仍保持为空是**准确的**：P2 摄取期确实没有做词法分析，
分析属于派生索引，其档案记在发布清单里。

### 8.2 融合、排序与重排（`retrieval-0.5.0-m1`）

执行顺序：多通道召回 → 权限/许可闸门 → 主键合并 → SEA-009 阈值与区域划分 → **权威分档（硬约束）** → 档内按 `rerank_score` 排序 → 结果粒度处理。公开文档模式在各区域内按 `document_id` 折叠，再执行 SEA-008 跨文档去重簇折叠；AI 证据模式保留不同 `chunk_id`，只执行去重簇处理。

`retrieval-0.5.0-m1` 相对 `retrieval-0.4.0-m1` 改变的是用户可见结果单位，而不是召回或向量资产：文档类命中按 `document_id` 折叠，保留最终排名最高的切片作为标题、章节、摘要与定位代表；符号仍按 `symbol_id` 展示。`results[]` 与 `exploratory[]` 分别计数，因此 `document_match_count` 只统计本次已观测且进入同一区域的该文档切片，不代表文档全部切片，也不跨区域或推断尚未读取的候选。公开模式的 `returned`、`eligible_observed` 与 `has_more` 基于文档折叠集合；AI 证据模式按去重后的切片集合计算。

**跨通道融合用 RRF**：关键词 BM25、符号匹配档位与向量余弦分处三个不可比量纲，
加权求和需要先标定归一化系数，而当前只有机器构造的临时标注
（`annotation_status: provisional_machine`，按 SRS §11 不得用于 P0 判定），
在其上标定等于把过拟合固化进配置。RRF 只用通道内名次，`k=60` 是文献惯例常数而非学习到的权重。

**重排是确定性特征打分器**，不是学习到的模型。特征为精确锚点、融合分、版本适用性、
权威等级与生命周期；权重按 2 的幂次分层（16/8/4/2/1）作**次序编码**，
使高优先特征的满级差异严格压过全部低优先特征之和。归一化后 `rerank_score ∈ [0,1]`。
cross-encoder 留作后续可替换实现，替换时提升 `rerank_profile_version` 并重跑评测集。

**权威分档不是重排的一个特征**：做成可被其它特征抵消的加权项，意味着某次权重调整
就能让候选资料压过官方资料，而 SEA-010 不允许这种可能性存在。实测依据：摄入
`arkui_specs_candidate`（候选，权威 C）与 `arkui_ace_engine_evidence`（实现证据）后，
纯 BM25 让 C 档文档压过官方文档，历史开发问题查询集 `scenario_m0` 的 Hit@3 从 0.9412 跌至 0.8235。
该文件名为兼容既有基线保留，评测实际通过通用 `document_search()` 回放，不代表独立场景检索服务。
分档后恢复至 0.9412。

分析器、融合与重排三份档案连同嵌入模型一起写入发布清单；其中任何一项变更都必须
提升对应版本号、重建派生索引并重跑评测集（SEA-015）。

### 8.4 向量复用

发布重建原本对全部 164,631 个切片重算嵌入，实测约 1 小时。这使得任何需要重建的
变更（新增人工文档、调检索参数）都变成一次小时级操作。`VectorCache` 按**内容寻址**
缓存向量，重建只嵌入真正变化的切片：全量重建从约 1 小时降到 **196.8 秒**。

三个关键判断：

**复用是否安全，实测而非假设。** 同一段文本在不同批次、不同批内位置上的输出
逐位相同（`max|diff| = 0.0`），因此命中缓存与重算等价。若嵌入依赖批次组成，
缓存会让两次构建产出不同的 `vectors.npy`，破坏发布可重现性。实测验证：复用后重建的
发布与原发布在全部 164,631 个共同切片上向量逐位相同。

**键必须是文本而不是 `chunk_id`。** `chunk_id` 只覆盖切片自身正文，而送进模型的
`embed_text` 还含来自**前一个切片**的 150 字符重叠（chunk-md-1.2.1）。前一切片改动时，
本切片的 `chunk_id` 不变而 `embed_text` 已变；按 `chunk_id` 复用会取到过期向量，
而相似度依然落在正常区间，没有任何迹象。实际以嵌入器**真正消费**的文本
（`Embedder.input_key`，当前为前 512 字符）为键，否则文档尾部改动会让头部未变的切片
也未命中，而它们重算出来的向量与原来逐位相同。

**档案指纹进目录名。** 模型、维度、归一化口径或输入长度预算一变，缓存目录随之改变，
旧向量在结构上不可能被读到。写成条件判断的话，漏一个字段就是静默串用——
两个不同模型的向量算出的余弦相似度仍然是个 0—1 之间的数，但排序毫无意义。

缓存位于 `work/vector-cache/<fingerprint>/`，采用**追加式**原始 float32 行存储：
整份重写会在每次构建上付出 336 MB 的 IO，而新增部分通常只有几条。
读取用 `np.memmap` 且**先把命中行拷贝出来再释放映射**：Windows 上 mmap 会锁住文件，
之后的追加写会以 `Errno 22` 失败，而这条路径只在有未命中时才走到。

缓存命中统计进 `BuildResult.counts`（运行记录）而**不进** `embedding_profile`（冻结档案）：
后者描述的是向量本身，混入命中率会让同一发布号的清单每次构建都不一样。

承接历史发布用 `release seed-vector-cache --release <id>`：不做任何推理，直接导入既有
向量（实测 5.4 秒导入 160,521 条；164,631 条中有 4,110 条因文本相同而合并）。
导入前逐字段校对发布清单的嵌入档案，不一致则拒绝。

### 8.3 相关性判定（SEA-009 / SEA-016）

判定由 `service/relevance.py` 统一承担，两条必要条件缺一不可。

**一、覆盖率**：查询的**判定单元**有多大比例出现在候选的索引文本里，阈值 0.6。
判定单元（`AnalyzedText.units`）与召回词项（`terms`）是两组不同的东西：
标识符拆出的子词对召回有用（`text_input` 要能找到 `TextInput`），但不能充当相关性证据。
实测用例 ref-020：iOS 类名 `UIViewController` 在本语料中并不存在，但拆出的
ui/view/controller 在 ArkUI 文档里遍地都是，覆盖率高达 3/4，于是本应无解的查询
拿到 5 条看似自信的答案。判定单元还会去掉下划线做规范化，让 `text_input` 与
`TextInput` 归一到同一个单元——该规范化只作用于 `units`，**不改变** `tokens`，
因此倒排索引内容不变、无需重建发布。

**二、区分度**：候选必须包含查询中**文档频率最低**的那个判定单元。
这条规则没有可调常数：不是「df 低于多少」，而是「df 最低的那个必须命中」。
证据是 P5 修好中文分词后暴露出来的——P4 的 `correct_no_result_rate=1.0` 其实是
SEA-005 缺陷的副产物（trigram 根本召不回中文双字词），而不是判定在起作用：

| 用例 | 缺失的关键词（df） | 命中的通用词（df） | 覆盖率 |
|---|---|---|---|
| scn-018 React Native 桥接 原生模块 注册 | react (4) | 桥接 733 / 原生 288 / 模块 11030 / 注册 4844 | 4/6 = 0.67 |
| scn-020 Jetpack Compose 迁移 自动 转换工具 | jetpack (0) | compose 263 / 迁移 1216 / 自动 2572 / 转换 1628 / 工具 1182 | 5/6 = 0.83 |

改用 IDF 加权覆盖率也救不回来（两例分别为 0.66 与 0.68，依然越过 0.6）：
真正起决定作用的事实是「查询中最具区分度的词在语料里没有支撑」，这是一条必要条件
而不是权重问题。该谓词**下推到召回**（FTS5 的 `AND "必要词"`、OpenSearch 的 `must`），
因为留在服务层过滤的候选仍然占用翻页预算——下推前有 7/40 个用例翻满 8 页仍无法
证明是否耗尽而只能返回 `has_more=null`，下推后降为 0 个。
后端不提供词项统计（`SearchBackend.term_statistics`）时本规则自动不生效：
宁可放宽，也不能凭猜测的区分度拒结果。

**符号命中只适用区分度规则，不适用覆盖率**：覆盖率问的是「这篇文档回应了查询的多少」，
对一个光秃秃的标识符无意义——查询「如何使用 Column 布局」对符号 `Column` 的覆盖率只有 1/4。

**语义通道没有绝对相关阈值**。实测 top1 余弦：可回答查询 0.701—0.823，
不可回答查询 0.604—0.695，两个区间几乎完全重叠（中间只差 0.006）。
在这种分布上取切分点就是把过拟合固化进配置，而且会让语料外查询拿到看似自信的结果。
因此向量召回只参与融合与排序，未被其它通道印证的语义命中落入 `exploratory[]`。
M1 正式发布前需人工 0—3 分级标注后重新标定并冻结阈值版本。

相对 `retrieval-0.2.0-m0` 的两处行为变更（SEA-008 簇折叠、附录 F 的 K+1 探测）已在同一知识库上逐题核对：40 个用例中只有 scn-002 发生变化（无命中 -> 第 4 位），无任何回退；归因为 K+1 探测把已观测候选从 10 扩到 20，权威分档随即把更靠后的 A 档文档提到前列。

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
| **P2 知识层与存储** | KnowledgeStore 接口 + SQLite 实现 + 32 张普通表/2 张 FTS5 虚表 + lifecycle/tombstone | **I2 成立**；删库后可从中间产物重建 | 已完成 |
| **P3 增量链路** | SyncOrchestrator、ChangeSet、本地 commit 差异、增量组装、锁、幂等与 tombstone | **I3 成立**；本地增量核心与回归资产保留；远程 clone/fetch/pull、调度、Webhook、镜像修复和远程状态管理不进入 M1 判据 | 本地核心已完成并冻结；远程入口延期至 V1 |
| **P4 服务层** | 单一 SearchService（当前 `search-contract-2.1.0`，历史基线 `search-contract-2.0.0`）+ `search-capabilities-1.0.0` + `search-error-contract-1.0.0` + `search-backend-2.0.0` + AdminService + FastAPI 薄封装；移除独立场景检索门面及固定证据缺口字段 | 响应、能力声明、HTTP 422 不支持能力错误和 Backend v2 契约测试通过；当前 `SqliteSearchBackend` 完成 v2 适配、支持 SEA-004 七个核心过滤器并通过全部既有评测回放；再以关键词/符号/仅向量/原生混合伪后端证明替换实现不修改 SearchService 控制流；文档搜索、组件/规范视图和 AI 调用共用同一执行路径，文档类结果按 `document_id` 折叠 | 已完成 |
| **P5 索引后端** | OpenSearch 后端 + 中文分析器 + 术语词典 + 通用语义/混合召回 + 版本化重排器与重排 profile | 双后端同评测集分数可比；SEA-015 分析器落地；发布清单冻结重排模型/profile/归一化口径，M1 能力声明包含三通道且 `rerank_enabled=true`、主结果 `rerank_score` 非空，AC-SEA-05 通过；不建立场景专用索引 | 已完成 |
| **P6 AI 助手与应用层** | L5 AIService（自主理解、按需澄清与通用检索、内容汇总、结构自适应建议报告、最小响应外壳与 ErrorResponse）+ L6 Web UI（附录 C） | SRS §8.6、§8.7 与附录 G 对应验收用例通过 | 进行中（L5 已落地，L6 未开始） |

本次方向调整的实施边界是 **P4/P5/P6**：P4 收口通用检索契约，P5 提升通用召回质量，P6 接入 AIService 与建议报告输出。P1 摄取、P2 知识事实和已冻结的 P3 本地增量核心均继续复用，不重建语料、不重做知识库，也不因删除场景检索而解冻远程同步能力。

P4 完成时的**未了结事项**（不属于 P4 判据，但会阻塞 M1 发布）：

| 事项 | 现状 | 归属 |
|---|---|---|
| MAN-006 来源链接 | 历史库可缺少 `upstream_url/source_commit_committed_at/fetched_at`；基于冻结证据的幂等修复工具已提供，但本文档不声称真实库已执行 | 操作员先审阅 dry-run，再显式 `--apply`；随后重建派生索引 |
| SEA-013 粘贴原文档 URL 定位 | 未实现；依赖上游链接与 UI，不在 P4 判据内 | P6 与 Web UI 一并实现 |
| `exploratory[]` / `degradation_notices[]` 展示 | 契约与测试已就位，无消费方 | P6 Web UI |
| `rerank_enabled` | P5 已置 true，主结果 `rerank_score` 非空 | 已解决 |
| 向量通道 | P5 已启用（`BAAI/bge-small-zh-v1.5`，512 维，DEC-005 定案） | 已解决 |

P5 完成时的**未了结事项**（不属于 P5 判据，但会阻塞 M1 发布）：

| 事项 | 现状 | 归属 |
|---|---|---|
| 语义通道相关性标定 | 当前无绝对相似度阈值（实测区间重叠，见 §8.3），向量只参与融合排序 | 需人工 0—3 分级标注后标定，M1 前完成 |
| nDCG 口径 | `label_scheme=binary`，仅用于同一评测集内的重排前后对比 | SRS §11.1 要求的人工分级标注 |
| 区分度规则的语料依赖 | 规则本身无可调常数，但 df 取自当前发布；语料大改后需重跑评测集确认 | 每次发布重跑 |

P6 当前状态（**进行中**，L5 已落地并全量测试通过，L6 未开始）：

| 完成判据 | 状态 | 证据 / 缺口 |
|---|---|---|
| 附录 G 最小响应外壳与 ErrorResponse | 已完成 | `service/ai_contracts.py` + `schemas/ai_{response,error}-1.0.0.schema.json`；冻结错误码表逐条锁定 |
| 只经 SearchService 获取 Wiki 内容（AIP-004） | 已完成 | 单一工具白名单；越权调用被拒并记入 `diagnostics.rejected_tool_calls` |
| 提示注入防护（AIA-007） | 已完成 | 每请求随机 nonce 数据块 + 回显拆解 |
| 来源索引不可伪造（AIA-018、§11.2） | 已完成 | 编号映射由服务持有，无对应命中的编号剔除并记入 `notices[]` |
| 资源上限与如实告知（AIA-019） | 已完成 | 检索次数/轮次/时长三道闸，触顶写入 `notices[]` |
| 默认不落库、显式保存草稿（AIA-009/010） | 已完成 | `save_draft()` 为唯一写入点，`review_status=unreviewed` |
| 会话隔离与 24 小时到期（AIA-011） | 部分完成 | `ai_sessions` 登记与 `purge_expired_sessions()` 已实现；「不进入普通备份」需部署侧验证（AC-AIA-12） |
| AC-AIP-01~04 / AC-AIA-01~03 的**硬约束** | 已完成 | `tests/regression/test_p6_ai_live.py` 10/10（真实 DeepSeek + 全量语料）：技术问题必触发检索、引用逐条可解析回 `chunks`/`symbols`、编号与正文对应、零越权工具调用 |
| §11.2 的 AI **质量指标** | **未完成** | 来源索引正确率 ≥95%、信息不足处理率 ≥95%、可辨识率 100% 均需**隐藏验收集 + 人工标注**（EVA-003/005）。有可用模型也补不上这一项——缺的是标注，不是模型 |
| 脱敏（AIA-012、AC-AIA-13） | **未完成** | `config/ai.json` 的 redaction 未启用；启用前须冻结规则并捕获实际请求逐字段核对 |
| 配额与预算告警（AIA-020） | **未完成** | 需用户/角色/全局配额，依赖认证体系 |
| L6 Web UI（附录 C 九页、UI-001~007） | **未开始** | 数据侧接口已就绪（见 §3.7、§3.8）；契约导出至 `schemas/openapi.json`（21 端点），交接说明见 `HANDOFF_FRONTEND.md` |
| MAN-010 发布后 60 秒可检索 | **已接受偏差**（2026-08-10） | 写库与入 FTS < 10 秒；向量复用后全量重建 196.8 秒（原约 1 小时）。项目负责人判定 3 分钟可接受，不再做增量发布。**AC-MAN-02（P0）因此不成立**，SRS §13 验收时需作为已批准偏差登记，不得计为通过 |

### 3.7 L5 读侧与治理面（为 L6 补齐）

附录 C 的九个页面中有五个之前没有任何可用接口。不先补这段，写前端时会走到“没有接口”，
然后要么编造接口签名、要么顺手自己造一个后端——后者会绕开 SearchService，正是 SEA-002/SEA-014 禁止的。

| 服务 | 职责 | 不变式 |
|---|---|---|
| `LibraryService` | 按标识读取文档正文/目录/翻译/去重簇/修订历史、符号详情与版本分组、SEA-013 链接定位 | 只读；正文由切片重组而不重读原文件 |
| `CatalogService` | 来源、排除规则、去重簇、发布清单、缺口、语料健康度 | 只读；闸门结论直接透出构建时的 `blocking_issues` |
| `AdminService`（扩展） | 生命周期流转、待审列表、远程地址登记 | 每次变更写 `audit_events` |
| `ManualDocumentService` | 人工文档上传、发布前流水线、状态流转与修订历史 | 草稿不进 `documents`/`chunks`；解析复用 Git 语料同一条路径 |

几条具体规则及其理由：

1. **正文拼接用 `chunks.text` 而不是 `embed_text`**。后者带 150 字符重叠（chunk-md-1.2.1），
   用它拼正文会让每个段落边界重复一遍。重叠只为召回存在。
2. **不重读原文件**。除了 `data/` 是只读证据区（MIG-002），更重要的是阅读页看到的必须
   **就是**检索命中的那份内容；绕过切片两者会随解析器版本静默分叉。
3. **`upstream_url` 为空时仍返回字段与状态**（UI-001）。省略它会让前端以为这份资料本来
   就没有外部来源，而真实情况是来源链接尚未补录（MAN-006）。
4. **SEA-013 不做语义傅底**。映射不成立时返回 `not_indexed` / `unknown_source` /
   `remote_not_registered`，绝不退化成关键词检索。一个看似合理但错误的定位，
   比一句“未收录”有害得多。类型层面也拦住了：非 `resolved` 状态不得携带 `document`。
5. **`tombstoned` 不在管理员可设状态内**。它由上游删除推导而来（§4.7），是事实不是决策；
   允许人工设置等于允许用审核动作伪造一条“上游已删除”的记录。

**SEA-013 的前提必须由证据补上**：链接定位需要冻结的上游地址，
不允许为了让页面可点而现编 URL。`repositories.remote` 的治理登记仍由
`AdminService.register_remote` 负责；`source_snapshots/documents/symbols` 的历史 provenance 由
`arkts-wiki-repair-provenance` 从冻结快照与 mirror origin 校验后回填。只有修复已审计执行、
派生索引已重建，普通 URL/固定 commit URL 的定位回归通过后，才能宣告该前提成立。
`repositories` 不参与知识摘要；provenance 修复又用不可变摘要证明正文与稳定 ID 不变，因此不影响 I2/I3。

### 3.8 人工文档上传链路（MAN-001、MAN-004~009、MAN-011）

**解析与切片复用 Git 语料那一条路径**（`MarkdownParser` + `config/chunking.json`），
不另写一套。人工文档一旦用不同的切片规则，它在检索里的行为就和其余语料不一样：
同样长度的正文被切成不同粒度，相关性阈值、去重折叠、定位全都随之偏移，
而这种偏移只有在用户抱怨"这篇搜不到"时才会被发现。

发布前的顺序由 MAN-004 规定，且顺序本身有含义：

```
格式校验 → 安全检查 → 解析 → 查重 → 元数据校验 → 预览 → 审核
```

- **查重必须在解析之后**：重复判定依据规范化正文的哈希，而规范化是解析的产物；
  放在解析前就只能比字节，同一份内容换个换行符就判不出重复。
- **元数据校验在查重之后**：让"这份内容已经存在"这种更根本的问题先暴露，
  而不是让上传者先补齐一堆元数据、最后才被告知重复。

其余几条硬约束：

| 约束 | 实现 | 理由 |
|---|---|---|
| 草稿不可被检索 | 草稿正文存 `work/manual/<document_id>/<content_hash>.md`，元数据与历史存 `manual_documents`；**只有 `publish()`** 写 `documents`/`sections`/`chunks` | 那两张表就是检索的事实源，未审核内容写进去就已可被搜到，MAN-004 的审核环节形同虚设 |
| 不可跳过审核（AC-MAN-08） | `publish()` 要求当前状态为 `in_review` | 直接调发布 API 是明确要挡的攻击面，不是便利功能 |
| 修订不留孤儿切片 | 每次持久化先 `remove_file_artifacts` | 内容变化则 `chunk_id` 变化，覆盖写碰不到旧切片，旧的会永远留在检索结果里 |
| 撤回/废弃/归档保留文档行 | 只删切片与章节，`documents` 行改状态 | 旧 `snapshot_url` 必须仍可解析并提示当前状态（§4.7） |
| 批量上传逐条判定 | 一条失败不回滚其余 | 整批回滚会让上传者为一个错别字重传全部文件，而它们之间本无事务关系 |
| 严格 UTF-8 解码 | 不用 `errors='replace'` | 静默替换会把损坏文件发布成满是 U+FFFD 的正文，而 MAN-011 要求格式损坏时明确拒绝 |

**MAN-007 是结构性保证而非约定**：人工文档位于保留前缀 `manual/<space>`，
`ingest/pipeline.py` 的 `_reject_manual_namespace` 拒绝任何落在该前缀下的摄取来源。
文档身份是 `h(repo_path, file_path)`，只要没有来源占用该前缀，Git 语料就**不可能**
生成相同标识。靠约定的话，某天新增一个 `repo_path` 恰好落在前缀下，覆盖会静默发生。

`config/manual_spaces.json` 声明各空间的 `source_kind` 与权威等级，并**参与**
`rules_fingerprint`——空间属性会进入 `search_facets` 并影响 §9.2 条件必填矩阵的判定，
确实改变派生产物，因此新增空间触发重建发布是正确行为。`manual_revision` 由
`manual_documents.revision_history_json` 的 `$.current.manual_revision` 提供，
发布构建通过 `json_extract` 读取，不需要改动 P2 schema。

**MAN-010 的现状**：上传到写库并进入 FTS 实测 < 10 秒，远在 60 秒预算内；
但检索走的是**发布快照**而非知识库，因此人工文档要出现在搜索结果里仍需重建发布。
向量复用落地后全量重建实测 **196.8 秒**（见 §8.4），仍超出 60 秒预算。
项目负责人于 2026-08-10 判定该耗时可接受，**不再实现增量发布**。因此 MAN-010 与
 AC-MAN-02（均为 P0）作为**已批准偏差**登记，而不是已达成——两者在验收报告里必须
分开写，否则下一个读到这里的人会以为 60 秒这个数字当初就满足了。
若将来重新要求达标，路径是把发布重建缩小到变更范围（只重建受影响文档的 facets
与倒排行）。

真实调用暴露并已修复的三个缺陷（均已加回归用例）：

| 缺陷 | 现象 | 修正 |
|---|---|---|
| AI 侧自造 `limit=8` | SEA-003 只允许 5/10/20，四次检索全部被拒，模型把预算花在重试上并最终无依据作答 | 取值域改为从 `SearchService.result_count_options` 生成并写进工具 schema 的 `enum`；写两份必然漂移 |
| 过程旁白进入最终报告 | 「我来帮你检索……」被拼进 `content`，而 AIA-010 保存的应是最终建议报告 | 正文取最后一轮输出；旁白仍流式推送，最后一轮为空时回退到全部拼接 |
| 章节路径原样透出 JSON 数组 | `["创建列表 (List)", "长列表的处理"]` 不是用户能读的定位（AIA-018） | 引用装配时解码为 `A > B` |

## 11. 已确认决策（ADR 摘要）

| ID | 决策 | 理由 |
|---|---|---|
| ADR-001 | 现有 12 个脚本全部收编进 `src/arkts_wiki/` 包 | 消除路径约定耦合、schema 分散、标识多实现 |
| ADR-002 | Node 解析器改为常驻 JSON-lines 子进程 | 消除进程启动开销与命令行拼接错误 |
| ADR-003 | P2 只做 SQLite 实现 + 仓储接口，P5 再上 OpenSearch | 先立接口后换实现，避免早期引入运维依赖 |
| ADR-004 | P4 做 SearchService 库 + FastAPI 薄封装，不含 UI | AI 与 UI 都依赖统一契约，需先于两者存在 |
| ADR-005 | P2 schema 已建立 32 张普通表与 2 张 FTS5 虚表 | 以 `knowledge/schema.sql` 为事实源；AIService 先复用既有 JSON 扩展字段，避免无必要迁移 |
| ADR-006 | 重命名一律展开为删除加新增，另记 `superseded_by` 关系 | 相似度无法区分重命名与内容雷同 |
| ADR-007 | 增量差异基于 `refs/wiki/prev` 固定而非完整历史 | 已验证浅克隆下分类与完整历史一致，避免全量 unshallow 的网络与磁盘代价 |
| ADR-008 | 取消独立场景检索；AIService 通过单一 SearchService 编排通用检索 | 现有场景入口没有独立后端，继续保留只会固化人为分类；职责收口后可沿 P4/P5/P6 推进且不触碰 P1/P2/P3 |

## 12. 历史资产处置与当前去向

本表是历史审计索引，明确区分“当前存在”“历史退役”和“V1 规划”，不是要求恢复旧脚本或补建同名文件的待办清单。

| 历史资产 | 状态 | 当前实际资产或阶段边界 |
|---|---|---|
| `baseline_audit.py` | 历史退役 | 基线证据保存在 `baseline/20260805_*` 等归档目录；M1 按 SRS BAS-001~003 读取归档结果，不存在同名运行模块。 |
| `build_mirrors.py` | V1 延期 | `sync/mirrors/` 在 M1 仅作只读 Frozen-regression 资产，`src/arkts_wiki/sync/gitmirror.py` 只提供本地裸镜像读取抽象；远程创建、fetch、修复与调度均属 V1。 |
| `migrate_rules.py` | 历史退役 | 一次性迁移已经关闭；现行规则由版本化 `config/` 与知识库记录承载，不保留迁移运行模块。 |
| `extract_snapshot.py` | 当前已收编 | `src/arkts_wiki/ingest/snapshot.py`。 |
| `parse_markdown.py` / `parse_pdf.py` | 当前已收编 | `src/arkts_wiki/ingest/parsers/markdown.py` 与 `pdf.py`。 |
| `tools/decl-parser/parse*.mjs` | 当前已替换 | `tools/arkts-parser/` 常驻服务与 `src/arkts_wiki/ingest/node_service.py`。 |
| `build_project_graph.py` | 当前已拆分 | `ingest/parsers/json5_config.py`、`ingest/parsers/typescript.py` 与 `knowledge/relations.py`。 |
| `build_release.py` | 当前能力已拆分 | 知识写入/发布事实由 `knowledge/writer.py`、`knowledge/store.py` 承载；派生检索资产与能力冻结由 `index/builder.py` 产出到 `work/releases/<id>/`，发布指针由 `index/builder.py` 的 `ReleaseRegistry` 写 `index_releases` 表并经 `cli/release.py` 操作；当前召回实现在 `index/backends/sqlite.py`，P5 才新增 OpenSearch 派生索引构建。 |
| `search.py` | 当前已收编 | `index/backends/sqlite.py`（召回）、`service/search.py`（阈值、去重折叠、排序与统一契约装配）、`service/http.py`（FastAPI 薄封装）及 `cli/`。 |
| `run_eval.py` | 当前已收编 | `service/evaluation.py` 与 `cli/evaluate.py`。 |
| `make_git_fixture.py` | 当前已收编 | `tests/fixtures/git_fixture.py`。 |

历史迁移采用“新旧并存、以 I2 证明等价、再关闭旧资产”的原则完成。此原则用于解释归档证据，不表示本次 P4/P5/P6 调整要重跑迁移，也不授权重开 P1、P2 或已冻结的 P3。
