# 人工文档入库、向量生成与检索发布实施准则

> 状态：**待实施的规范性准则**
>
> 基线日期：2026-08-11
>
> 适用仓库：`D:\Wiki`
>
> 目标：在不破坏冻结 Git/PDF 语料、既有读接口和统一检索契约的前提下，完成“上传 → 审核 → 候选入库 → 生成关键词/向量资产 → 验证 → 原子上线 → 搜索与 AI 可检索”的闭环。

本文是后续编码、评审和验收的门槛，**不代表功能当前已经完成**。文中的“必须 / 不得 / 应当”分别对应 MUST / MUST NOT / SHOULD。只有第 16 节的完成清单全部满足，才可以把人工文档功能标记为完成。

---

## 1. 依据、优先级与变更边界

实施时按以下优先级解释冲突：

1. `ARKTS_WIKI_SRS.md` 的 P0 要求，尤其是 IAM-001~003、PUB-001~003、MAN-001~011、SEA-002、AC-PUB-01~03、AC-MAN-01~09。
2. `ARCHITECTURE.md` 的分层、不变式、Release、统一 SearchService、人工命名空间与向量复用设计。
3. 本准则中针对当前缺口给出的增量实施约束。
4. `schemas/openapi.json` 及当前实现，作为兼容基线而不是新增功能的事实证明。

`HANDOFF_FRONTEND.md` 中“不要新增后端接口”的限制用于原 L6 前端交接阶段。本功能确实缺少认证、真实人工审核队列和发布任务状态接口，因此只允许新增第 7 节明确列出的接口；不得借机改造无关搜索、AI、目录或冻结来源接口。

### 1.1 本次必须完成

- UTF-8 Markdown 的单文件上传、直接编辑与已有批量能力的 HTTP 接入。
- 本地单管理员登录；不建设“切换用户/冒充用户”功能。
- 真正从 `manual_documents` 读取的审核队列和草稿预览。
- 人工状态机、服务端 RBAC、审计和幂等。
- 候选知识快照、分析后关键词索引、facet、向量资产的成套构建。
- 候选验证、原子上线、运行时切换、失败不影响旧 release、可回滚。
- 新文档通过原 `/v1/search`、`/v1/documents/{id}` 和 `/v1/ai/ask` 被使用。

### 1.2 本次不做

- 不修改或删除现有冻结 Git/PDF 语料。
- 不恢复远程 Git clone/fetch/pull、定时同步、Webhook 或镜像修复。
- 不为人工文档或 AI 建第二套事实库、第二套 SearchService 或场景专用索引。
- 不实现人工上传 PDF、OCR、HTML；M1 在线入口仍只接受 Markdown。
- 不更换当前嵌入模型、分析器、融合或重排规则。
- 不承诺 60 秒可检索。当前全量 release 重建实测约 196.8 秒，已是 MAN-010 的批准偏差；实施后必须继续如实记录，而不能写成“满足 60 秒”。

---

## 2. 当前基线：不得误判为已经完成

| 能力 | 当前事实 | 缺口 |
|---|---|---|
| 上传与切片 | `ManualDocumentService.upload()` 已复用 `MarkdownParser` 和 `config/chunking.json`，草稿写入 `work/manual/` 与 `manual_documents` | HTTP 没有真正的批量路由；上传/修订审计不完整；客户端可伪造上传人和治理字段 |
| 审核 | 有 `submit/reject/publish/...` 方法 | `/v1/admin/review-queue` 当前从 `documents` 读取；真正的 `in_review` 草稿尚未写入该表，因此不会出现 |
| 审核前端 | 有队列页面 | 页面用 `document_id` 调普通 document review/lifecycle 接口，绕过 `ManualDocumentService`；草稿也无法用正式阅读接口预览 |
| 知识入库 | `publish()` 会写 `documents/document_revisions/sections/chunks` 并调用 `sync_chunk_index()` | 多表写入、状态变化、审计与任务不是一个事务；失败可能留下部分状态 |
| 基础 FTS | 主库 `chunks_fts` 会立即更新 | 正式检索挂载 release 内的分析后 `facets.db/chunk_terms_fts`，不会读取刚写入的基础 FTS |
| 向量 | `IndexBuilder` + `VectorCache` 已存在；当前模型为 `BAAI/bge-small-zh-v1.5`、512 维 | `publish()` 不会触发 release 构建，也不会更新 `vectors.npy/vector_ids.json` |
| 正式检索 | 当前服务显式绑定 `rel-e29025df38c1a453`，含 164,631 条向量 | SearchService、LibraryService 和 AIService 启动后固定绑定；仅修改数据库 active 指针不会热更新进程 |
| 发布门禁 | release 构建与 `ReleaseRegistry` 已存在 | 当前四个 release 均 `validation_passed=0/is_active=0`，服务靠 `--release` 回放；这不是正式激活 |
| 权限 | 前端提示缺少 RBAC | 后端没有认证；`uploaded_by/actor/reviewer` 都来自请求体，可被伪造 |
| `searchable` | 当前按人工状态是否为 `published` 判断 | 没核对活动 release 是否包含该 revision，可能把“写入作者库”误报成“搜索和 AI 已可见” |

当前 `rel-e29025df38c1a453` 的完整关键词、facet 和向量资产可以继续作为回放基线，但其全局发布门禁仍包含冻结语料的历史元数据缺口。**新增人工文档自身合规，不会自动消除这些全局缺口。**

迁移和发布全过程必须保护当前 10,619 条文档、164,631 个切片和 26,259 个符号；这些计数可因成功加入人工文档而增长，但不得因迁移或失败候选无解释地减少。

---

## 3. 不可破坏的不变式

1. **一个检索事实入口**：文档搜索、组件/规范视图和 AI 只能使用同一个 `SearchService`；AI 不得直接访问数据库、向量文件或后端索引。
2. **草稿隔离**：草稿和待审正文不得出现在活动 knowledge snapshot、`documents/sections/chunks` 的在线视图、关键词索引、向量索引、总览、搜索或 AI 证据中。
3. **人工命名空间隔离**：人工文档只能位于已登记的 `manual/<space>`；摄取管线继续结构性拒绝任何 Git 来源占用 `manual/`。
4. **解析一致**：人工 Markdown 必须复用 `MarkdownParser`、同一 `chunking.json` 和同一 identity 规则，不另写切片器。
5. **候选不可见**：人工发布、修订、撤回、归档和恢复都先生成不可见候选；验证完成前，旧在线 release 保持不变。
6. **成对发布**：知识快照、facet、分析后倒排、向量、能力声明和 manifest 必须属于同一 `index_release_id`，不得混用。
7. **发布资产不可变**：不得就地修改当前 release 的 `facets.db`、`vectors.npy`、`vector_ids.json` 或 manifest；只能构建新目录。
8. **向量标识对齐**：`vector_ids.json` 的顺序必须与 `vectors.npy` 行顺序一一对应。任何数量、维度、有限值或 ID 校验失败都阻止上线。
9. **状态与可检索性分离**：当前草稿/审核状态、已激活 revision 和索引任务状态是三个事实，不能再用一个 `state` 推断全部含义。
10. **身份来自服务端**：上传人、审核人和操作人必须来自认证会话；请求体同名字段只作迁移兼容，不得作为授权或审计依据。
11. **写操作必审计**：上传、修订、提交、批准请求、退回、发布上线、撤回、废弃、归档、恢复、重试、激活和回滚全部产生审计事件。
12. **冻结证据不动**：不得写入 `data/`、`sync/mirrors/`，不得批量批准、删除或改写现有 Git/PDF 文档来“让队列变干净”。
13. **失败保持旧版**：解析、数据库、索引、向量、门禁、审计或切换任一阶段失败，在线查询只能继续使用完整旧 release。
14. **契约单一来源**：FastAPI 请求/响应模型是 HTTP 契约源，OpenAPI 必须重新导出，TypeScript 类型必须重新生成，禁止手改生成文件。

---

## 4. 目标流程与状态模型

```mermaid
flowchart TD
    A["编辑者登录"] --> B["上传或编辑 Markdown"]
    B --> C["格式 → 安全 → 解析 → 查重 → 元数据 → 预览"]
    C --> D["manual_documents: draft"]
    D --> E["提交审核: in_review"]
    E -->|退回并写原因| D
    E -->|审核者批准发布| F["事务写批准事实 + 审计 + 持久任务"]
    F --> G["复制活动知识快照并只在候选库物化获批 revision"]
    G --> H["IndexBuilder: facet + 分析后倒排 + 向量"]
    H --> I["门禁 + 一致性 + 关键词/向量/阅读冒烟"]
    I -->|失败| J["任务 failed；旧 release 继续服务"]
    I -->|通过| K["原子切换 RuntimeBundle"]
    K --> L["状态 published + active revision + searchable"]
    L --> M["原 /v1/search、阅读页与 AI 共用新 release"]
```

### 4.1 两套正交状态

人工文档现有状态值继续保留：

`draft / in_review / published / rejected / withdrawn / deprecated / archived`

但必须另行记录检索发布状态：

`not_started / queued / snapshotting / building / validating / activating / active / failed / blocked`

规则：

- `publish` 请求到达后，当前 revision 在 release 激活前保持 `in_review`；HTTP 返回任务而不是提前返回“已可检索”。
- 只有候选 RuntimeBundle 成功激活后，当前 revision 才转为 `published`，并登记 `active_revision_id` 与 `active_release_id`。
- 新 revision 处于 `draft/in_review` 时，旧 `active_revision_id` 仍可检索；新版正文不得泄露。
- 撤回、废弃、归档和恢复也必须经过候选 release。在线状态只在切换成功后改变。
- `searchable=true` 必须由当前活动 release 的 membership 证明，不能只检查 `manual_documents.state`。

### 4.2 允许的状态边

| 操作 | 允许来源状态 | 请求后 | 激活成功后 |
|---|---|---|---|
| 上传新文档/新 revision | 不存在、`draft`、`rejected` 或已有 active revision | `draft` | 不触发激活 |
| 提交审核 | `draft`、`rejected` | `in_review` | 不触发激活 |
| 退回 | `in_review` | `rejected` | 不触发激活 |
| 批准发布 | `in_review` | 保持 `in_review` + `queued` | `published` + 新 active revision |
| 撤回 | `published` | 旧版继续在线 + removal job | `withdrawn`，正文退出检索 |
| 废弃 | `published` | 旧版继续在线 + removal job | `deprecated`，正文退出默认检索 |
| 归档 | `published` | 旧版继续在线 + removal job | `archived`，正文退出检索 |
| 恢复 | `withdrawn/deprecated/archived` | 旧在线状态不变 + restore job | `published`，正文重新进入检索 |

其它状态边必须返回 `409 invalid_manual_transition`，且数据库、文件、任务和审计除“拒绝事件”外不得产生业务变化。

---

## 5. 作者库与在线 RuntimeBundle

要满足 PUB-001~003 和真正可回滚，不能继续让所有在线读取直接使用会被人工发布修改的唯一 `work/knowledge.db`。

### 5.1 默认实现

- `work/knowledge.db` 作为**作者库/控制库及 legacy 基线**：保存草稿、修订、审计、发布任务和 release registry；批准请求不得先把候选正文写进当前在线知识视图。
- 每个新 release 在独立 staging 目录生成一个一致的只读知识快照，并与索引资产一起组成 RuntimeBundle：

```text
work/releases/<index_release_id>/
  knowledge.db
  facets.db
  vectors.npy
  vector_ids.json
  capabilities.json
  manifest.json
```

- `SearchService`、`LibraryService` 和 AI 使用同一个 RuntimeBundle；人工管理、审核和任务服务使用控制库。
- worker 从当前活动 RuntimeBundle 的 `knowledge.db` 复制候选快照，然后**只在候选快照中**物化获批 revision。第一次从 legacy 模式迁移时才以经核对的 `work/knowledge.db` 为 bootstrap 来源。
- 查重必须同时覆盖活动 RuntimeBundle、控制库中的未决人工 revision 和当前候选，不能因为控制库与在线快照拆分而漏掉已发布主文档。
- RuntimeBundle 的 `knowledge.db` 是**正式知识投影**，不是控制库的原样备份。它只包含阅读与检索所需的已发布事实。`IndexBuilder` 当前需要从 `manual_documents.revision_history_json` 读取 `manual_revision`，因此 bundle 可以保留**仅对应本 release 已批准 revision 的最小人工发布投影**；未发布 revision、草稿历史、认证密码/会话、publication jobs、私有 AI 会话和其它控制面数据必须排除或清空。
- bootstrap 即使使用 SQLite backup API 获取一致输入，也必须在 staging 中按表白名单生成正式知识投影，并在 manifest 前验证不存在草稿、凭据或会话；不得把控制库敏感数据随 release 分发。
- legacy release 没有 `knowledge.db` 时只允许显式回放，并在能力/管理页面标明 `legacy_replay`；自动人工发布必须先完成 managed release bootstrap。
- 可以采用其它内部实现，但必须证明 AC-PUB-02：持续查询期间每个响应只来自完整旧 bundle 或完整新 bundle，且回滚能恢复相同知识正文和索引。只翻 `index_releases.is_active` 指针而继续读取可变主库，不满足本准则。

### 5.2 快照与保留

- 使用 SQLite 在线 backup 或等价的一致性快照机制，不得在文件仍被写入时直接复制数据库文件。
- 最终 RuntimeBundle 必须从一致快照按允许表/行投影；“一致性快照”不授权复制私有控制表。
- 发布写操作使用全局 `publish:index` 锁；普通草稿上传可继续，但候选高水位必须记录在任务中。
- 至少保留 active 和上一 verified release；失败候选按保留策略清理，但 manifest、错误与审计必须留下。
- 构建前必须检查磁盘空间。空间不足时任务进入 `blocked/disk_space`，不得先删除旧 release 再尝试。

---

## 6. 数据与事务准则

### 6.1 建议新增的持久事实

可按现有 SQLite 风格设计，但至少要能表达：

- `publication_jobs`：任务 ID、人工文档/revision、父 release、候选 release、阶段、状态、尝试次数、lease、进度、错误码、时间、请求人。
- `manual_publications`：每个 manual revision 的批准、候选、激活、撤回状态，以及对应 release；用于区分 current revision 与 active revision。
- 认证会话或其服务端撤销记录；密码哈希和会话秘密不得进入普通配置、正文、索引或日志。
- 如采用 outbox，任务领取和业务写入共用同一数据库事务。

新增表/列必须：

1. 提升 `KNOWLEDGE_SCHEMA_VERSION`；
2. 提供从 `knowledge-1.0.0` 出发的幂等迁移与 dry-run；
3. 迁移前用 SQLite backup 创建可恢复备份；
4. 验证原文档数、内容 digest、现有 release 登记和审计行不变；
5. 不得只修改 `schema.sql` 后要求用户删库重建。

### 6.2 单一事务 / Unit of Work

当前 `_persist()`、状态切换和审计分别 commit，必须重构为调用方控制事务。一次批准请求在**控制库**中至少将以下操作置于同一事务：

- 再次读取并 CAS 校验 `manual_document_id + revision_id + state=in_review`；
- 再解析、查重和发布元数据校验；
- 写批准请求历史、授权决定和审计；
- 写唯一、可恢复的 `publication_job/outbox`；
- commit。

任一步失败必须 rollback。不得出现“正文已写但没有状态/审计/索引任务”。

worker 领取任务后，在候选 `knowledge.db` 的单一事务中写 `documents/document_revisions/sections/chunks`、同步基础 FTS 并执行完整性检查；失败时丢弃或隔离整个候选快照，不回写在线 RuntimeBundle。候选激活成功后，控制库再以单一事务记录 published/active revision、job、registry 与激活审计。

幂等键至少绑定：

`manual_document_id + revision_id + action + parent_release_id + rules_fingerprint`

相同键重试返回原任务；同一 revision 不得并发启动两个 release 构建。

### 6.3 元数据所有权

| 字段 | 事实来源 |
|---|---|
| `uploaded_by/reviewer/actor` | 认证会话，客户端值不可信 |
| `repo_path/source_kind/authority_level/corpus_dialect` | `config/manual_spaces.json` 的已登记 `space`，服务端派生 |
| `document_id/revision_id/content_hash/snapshot_url/indexed_at` | identity、候选构建与激活流程派生 |
| 标题、作者、平台、API Level、语言、文档类型、更新时间、外部 URL | 编辑者提交，服务端强类型校验 |
| `authorization` 及批准依据 | 审核者/管理员决定并审计；编辑者不能自行把内容变为已授权 |
| `review_status/lifecycle_state/index_status` | 状态机和发布协调器派生 |

草稿允许保存 `authorization=pending`，但发布门禁只接受服务端记录的 `approved`。`space` 必须来自配置枚举，`source_kind` 不允许客户端覆盖。`doc_type`、`platforms`、`api_levels` 和 URL 必须使用与 schema 一致的类型和值域。

---

## 7. HTTP 接口兼容与新增接口

### 7.1 保持路径和语义的接口

| 接口 | 实施要求 |
|---|---|
| `POST /v1/manual/documents` | 保持路径与主要请求字段；`uploaded_by` 改为可选 deprecated 字段并忽略，真实上传人来自会话；返回使用明确 response model |
| `POST /v1/manual/documents/{manual_document_id}/{action}` | 保持 `submit/reject/publish/withdraw/deprecate/archive/restore`；`actor` 兼容接收但忽略；`action` 在 OpenAPI 中用枚举 |
| `GET /v1/manual/documents/{manual_document_id}` | 保留原字段，增量返回当前 revision、active revision、metadata、受权限保护的正文/预览、历史和 retrieval status |
| `GET /v1/admin/review-queue?status=&limit=` | 保持路径、参数名和 `{"documents": []}` 包裹；数据源改为 `manual_documents` 当前 revision；冻结 Git/PDF 永不出现 |
| `GET /v1/admin/audit/{object_id}` | 保持；人工对象使用 `manual_document_id` |
| `POST /v1/admin/documents/{document_id}/review` | 保留给普通已入库文档治理；遇到 `manual/*` 返回 409，禁止绕过人工状态机 |
| `POST /v1/admin/documents/{document_id}/lifecycle` | 同上；人工文档页面不得调用 |
| `/v1/search`、`/v1/documents/{id}`、`/v1/ai/ask` | 请求/响应语义保持；它们是最终验收新文档的既有入口 |

审核队列行至少返回：

```json
{
  "manual_document_id": "manual-...",
  "document_id": "doc-...",
  "revision_id": "rev-...",
  "active_revision_id": null,
  "state": "in_review",
  "review_status": "in_review",
  "title": "标题",
  "repo_path": "manual/internal",
  "file_path": "guides/example.md",
  "metadata": {},
  "uploaded_by": "admin",
  "edited_at": "2026-08-11T00:00:00+08:00",
  "retrieval_status": {
    "status": "not_started",
    "job_id": null,
    "release_id": null
  }
}
```

`publish` 改为异步受理，成功建议返回 `202 Accepted`：

```json
{
  "manual_document_id": "manual-...",
  "document_id": "doc-...",
  "revision_id": "rev-...",
  "state": "in_review",
  "job_id": "publish-job-...",
  "retrieval_status": {
    "status": "queued",
    "active_release_id": "rel-old",
    "candidate_release_id": null
  }
}
```

迁移期间前端客户端必须把 200 和 202 都视为成功 2xx；服务端不得在激活前返回 `searchable=true`。

`ManualActionPayload` 必须扩展为强类型字段：`note`、可选 deprecated `actor`，以及仅在 publish 时由 reviewer/admin 提交的 `authorization_decision` 和 `authorization_basis`。编辑者上传时可声明待确认授权信息，但不能自行形成服务端的 `approved` 授权事实；缺少批准依据时 publish 返回明确门禁错误。

### 7.2 最小新增接口

| 接口 | 用途 | 权限 |
|---|---|---|
| `POST /v1/auth/login` | 本地管理员登录 | 匿名 |
| `GET /v1/auth/session` | 当前主体与角色 | 当前会话 |
| `POST /v1/auth/logout` | 注销当前会话 | 当前会话 |
| `GET /v1/admin/publish-jobs/{job_id}` | 查询构建/验证/激活状态 | reviewer/admin |
| `GET /v1/admin/publish-jobs?manual_document_id=...` | 查看文档发布历史 | reviewer/admin |
| `POST /v1/admin/publish-jobs/{job_id}/retry` | 对可重试失败重新入队 | admin |
| `POST /v1/manual/documents/batch` | 暴露已有逐条判定批量能力 | editor/admin |

不新增用户切换或 impersonation 接口。

### 7.3 错误与安全行为

- 未登录写操作：`401 authentication_required`。
- 已登录但角色不足：`403 permission_denied`。
- 非法状态边、重复并发批准或手工文档误走普通治理接口：`409`。
- Pydantic 结构错误：`422`。
- 人工流水线拒绝继续保留 `stage/code/message/context`，不得只返回“上传失败”。
- 发布任务失败不把原 publish 请求改成假成功；任务详情返回稳定 `error_code`、阶段与可重试性。
- 所有错误带 `request_id`，日志不得包含正文、密码、Cookie、AI 密钥或完整令牌。

---

## 8. 认证与 RBAC（本地单管理员）

本次只建设单管理员登录，不做多用户管理页面和切换用户。内部权限模型仍按 capability 实现，管理员同时拥有 editor、reviewer、release_manager，便于以后接 SSO 而不重写业务判断。

- 使用 `HttpOnly`、`SameSite=Strict` 会话 Cookie；非 GET 写请求校验 Origin/CSRF。
- 本地密码只以强密码哈希保存，初始秘密由环境变量或一次性初始化命令提供，不进入 Git。
- 会话有过期、注销和服务端撤销能力。
- 普通搜索、阅读、总览和 AI 按当前本地产品决定保持免登录；人工草稿、审核、发布任务和管理写操作必须登录。
- 前端路由守卫只改善体验；服务端 RBAC 才是安全边界。
- `metadata.author` 是内容作者，不等于登录上传人，前端必须分开显示。

---

## 9. 候选 release、关键词索引与向量生成

### 9.1 Worker 固定步骤

持久化任务 worker 必须串行执行以下步骤，并把阶段写入 `publication_jobs`：

1. **claim**：用 lease/CAS 领取任务；崩溃后的过期 lease 可恢复。
2. **snapshotting**：从当前活动知识快照生成一致的候选 `knowledge.db`，只在候选库物化本任务批准的 revision，运行全库 `reconcile_store` 更新去重簇与译文关系，再记录 knowledge digest 和高水位。
3. **building**：以候选库为唯一输入，在临时目录运行 `IndexBuilder`，生成 `facets.db`、分析后倒排、能力声明和向量资产。
4. **validating**：执行全局门禁、结构一致性、目标 revision membership 和候选服务冒烟。
5. **activating**：构造完整新 RuntimeBundle，在发布锁内切换。
6. **active**：更新 job、manual publication、状态与审计；此时才对外返回 `searchable=true`。

worker 不得在 HTTP 请求线程里执行约 3 分钟的构建。服务重启后必须从持久任务恢复，不能只靠内存队列。

### 9.2 向量规则

- 从父 release manifest 加载嵌入档案，不得用代码默认值悄悄换模型。
- 当前档案为 `BAAI/bge-small-zh-v1.5`、512 维、L2 normalization、输入 512 字符；任何档案变化必须显式新版本并重跑评测。
- 使用现有 `VectorCache`，缓存键继续基于 `Embedder.input_key(embed_text)`，不得改成 `chunk_id`。
- 构建仍扫描候选 snapshot 中的全部 eligible chunks，但只为新增/变化的嵌入输入计算向量；旧向量逐位复用。
- 新 `vectors.npy` 和 `vector_ids.json` 必须完整生成，不能对活动文件做 append 或原地覆盖。
- 向量缓存按 fingerprint 加排他锁；索引先写临时文件再 `os.replace`。若崩溃留下未登记的 float32 尾行，恢复逻辑必须校验并截断或废弃缓存，绝不能错用行号。
- 新增 `index_input_digest`，覆盖 `IndexBuilder._iter_rows()` 实际消费的全部字段及 rules/analyzer/retrieval/embedding profile；不能只用当前未覆盖全部索引输入的 `knowledge_digest` 生成 release ID。

### 9.3 构建目录原子性

当前 builder 直接写最终 release 目录的方式必须加 staging：

```text
work/releases/.building/<job_id>/...
        ↓ 全部文件关闭、校验、manifest 完成
work/releases/<release_id>/...
```

- 最终目录已存在且 manifest/digest 完全一致时视为幂等命中。
- 最终目录已存在但内容不一致时必须报冲突，不得先删除其中的 `facets.db`。
- 只有 staging 校验完成后才原子 rename；失败目录不能被服务加载。
- manifest 必须记录 RuntimeBundle 各资产的相对路径、大小和 SHA-256；不得写 `.building` 绝对路径。

### 9.4 OpenSearch（仅在已配置时）

- SQLite RuntimeBundle 是当前本地验收路径；未配置 OpenSearch 时必须明确记录 `not_applicable`，不能声称远端索引已经更新。
- 已配置 OpenSearch 时，每个候选 release 使用带 release ID 的新索引名，完成 bulk、refresh、数量/抽样/向量校验后才切 alias。
- OpenSearch alias 与本地 runtime 的切换必须由同一发布任务协调；任一侧失败都保持旧 alias 和旧 RuntimeBundle。
- 回滚切回上一 release 的 alias，不重建也不覆盖旧索引。

---

## 10. 门禁、当前全局阻断与正式上线前置

候选必须分别记录：

- `build_ok`：资产是否完整构建；
- `quality_ok`：质量与一致性是否通过；
- `publishable`：是否允许切换为正式在线 release。

三者不能合并为一个布尔值。“构建完成”不等于“允许发布”。

### 10.1 当前必须先处理的阻断

截至基线日期，所有登记 release 都未激活；`rel-e29025df38c1a453` 也为 `validation_passed=false`。现有 manifest 记录的历史阻断为：

| 阻断 | 检索行数 |
|---|---:|
| `missing_upstream_url` | 190,890 |
| `upstream_url_unresolved` | 190,890 |
| `missing_fetched_at` | 190,091 |
| `missing_source_commit_committed_at` | 190,091 |
| `missing_source_commit` | 26,259 |
| `missing_manual_revision` | 799 |
| `missing_edited_at` | 799 |

后两项来自当前 PDF/file source 被映射为 `manual_external` 却没有对应人工修订事实。修复时必须纠正来源分类或补真实事实，不能伪造 revision。

因此，在真实全库上自动激活人工 successor release 前，必须二选一：

1. **首选**：修复冻结语料的来源元数据与分类，使完整 release 通过现有门禁；或
2. 另行形成经项目负责人批准、写入 SRS/Architecture/审计的“精确绑定旧 knowledge digest 的基线豁免 + 新增缺口零增长”机制。

在未完成上述决策前：

- 可以实现和测试候选构建；
- 可以在隔离环境显式回放候选；
- **不得**把 `validation_passed` 伪造成 true；
- **不得**把 `--release` 回放称为正式激活；
- **不得**宣称人工文档自动上线功能已经验收完成。

若采用基线豁免，它必须单独保存 `inherited_blocking_issues` 与 `new_blocking_issues`，默认只允许 `new_blocking_issues=[]`，并在 UI 和 gap notices 中继续展示历史阻断。豁免不得静默写进普通配置。

### 10.2 候选一致性检查

激活前至少验证：

- `KnowledgeStore.check_integrity()` 的阻断指标全部为 0；
- manifest、capabilities、数据库登记和目录名的 release ID 一致；
- knowledge digest 与候选 snapshot 一致；
- `index_input_digest` 与本次构建实际读取的全部索引输入一致；
- `vector_count == vector_ids 数量 == vectors.npy 行数`；
- vector IDs 唯一、均存在于候选 chunks；矩阵维度正确、全部有限、符合 normalization；
- 新 manual revision 的全部目标 chunks 出现在候选知识快照、分析后倒排、facet 和 vector IDs 中；
- 候选已执行与冻结摄取相同的全局对账，dedup/translation 关系无孤儿且不依赖批次顺序；
- `chunks_fts` 和 `chunk_terms_fts` 行数等于候选 chunks，`symbol_terms_fts` 行数等于 symbols，`search_facets` 行数等于 chunks + symbols；
- source kind、authority、platform、license、review 与 lifecycle 派生正确；
- 无孤儿 chunk/section/relation，无旧 revision 的泄漏或错误 membership；
- `/v1/capabilities` 候选声明仍包含实际可用的 keyword/symbol/vector 通道；
- 40 条既有检索评测和新增人工文档冒烟无非预期回退。

当前机器构造标注只可作为同集回归守护：Hit@1 不低于 0.9118、Hit@3 不低于 0.9706、Hit@5 不低于 1.0、MRR 不低于 0.9471、nDCG@10 不低于 0.9629、来源可追溯率与正确无结果率保持 1.0、错误零结果率保持 0.0。它们不得冒充 SRS 要求的人工 P0 质量验收。

---

## 11. 原子激活、热切换与回滚

仅执行 `ReleaseRegistry.activate()` 不够，因为当前 SearchService、LibraryService 和 AIService 都在进程启动时绑定旧对象。

### 11.1 RuntimeRouter

新增一个线程安全的 RuntimeRouter（名称可调整），持有当前完整 RuntimeBundle：

- read-only knowledge store / LibraryService；
- SearchBackend / SearchService；
- capabilities 与 release metadata；
- AIService 使用的同一 SearchService 引用或代理。

激活流程：

1. 在锁外完整打开并自检新 bundle；
2. 获取 activation 写锁，短暂阻塞新查询；
3. 在同一受控临界区更新 registry 指针并交换 runtime 引用；
4. 释放锁；新请求只看到新 bundle；
5. 等旧请求引用归零后关闭旧数据库、mmap 和 backend。

提交或 runtime swap 失败时，指针和 runtime 都恢复到旧 bundle。进程在临界区崩溃时，重启恢复逻辑必须以已提交 registry 和完整 manifest 重新装配，不加载 `.building` 目录。

### 11.2 回滚

回滚切换的是上一套完整 RuntimeBundle，而不是只改 release ID。回滚不得删除：

- 人工原文和所有 revision；
- 发布任务与错误；
- 审计事件；
- 新 release 资产（按保留策略稍后清理）。

回滚后固定基线查询、正文、capabilities 和向量 ID 必须与原 release 一致。

### 11.3 故障恢复表

| 故障 | 必须行为 |
|---|---|
| 原件写入失败 | 使用临时文件 + flush/fsync + 原子 replace；失败不创建可见 draft。内容寻址孤儿文件可由审计后的 GC 清理 |
| 批准事务任一步失败 | 控制库 rollback；不留下批准状态、审计缺口或无任务的业务事实；旧 runtime 不变 |
| worker 进程崩溃 | 持久 job 的 lease/heartbeat 超时后幂等重领；不得只依赖 FastAPI `BackgroundTasks` |
| 磁盘满、模型不可用、cache/profile 异常、facet/manifest 写失败 | 候选进入 failed/blocked，保存结构化错误；staging 隔离；旧 runtime 继续服务 |
| 构建时又有新的批准 | 当前 job 固定高水位；新批准进入下一幂等 job，不得悄悄漏入或漏掉 |
| 激活中崩溃 | 启动时验证 active 指针对应完整且 checksum 正确的 bundle；不完整则拒绝加载并恢复上一 verified release |
| 新 release 上线后异常 | 成对回滚知识快照、索引、capabilities 与运行时；保留候选、人工 revision、任务和审计 |

---

## 12. 搜索与 AI 接入规则

- 新文档上线后继续通过原 `/v1/search` 进入关键词、符号和向量融合；不得新增“人工文档搜索”后门。
- 关键词通道必须使用与当前 release 相同的版本化 analyzer。
- 向量通道只是统一召回的一部分；当前没有可用绝对语义阈值，vector-only 结果可能进入 `exploratory[]`，前端必须继续如实隔离。
- AI 的 `wiki_search` 继续调用同一个 SearchService。切换成功后 AI 自动使用新 release，不需要“训练 DeepSeek”或维护单独 AI 向量库。
- 一次完整 AI ask/SSE 从开始到结束必须持有同一个 RuntimeBundle lease；不能在多轮 `wiki_search` 之间切 release，否则一份回答会混入两个知识快照。
- AI 引用必须包含新文档稳定的 `document_id/revision_id/chunk_id/snapshot_url`，且 `diagnostics`/响应 release ID 与检索 release 一致。
- 撤回、废弃或归档后的正文不得继续出现在 keyword、vector 或 AI 证据中，但固定 snapshot URL、修订历史与状态说明仍可解析。

---

## 13. 前端适配

### 13.1 人工文档页

- 作者字段与登录上传人分离；删除 `uploaded_by=author` 的现有耦合。
- `space` 只显示服务端登记值；不允许自由输入来源类型、authority 或 dialect。
- 显示格式、安全、解析、查重、元数据、预览、审核各阶段的明确错误。
- 上传成功后显示 `manual_document_id`、current revision、active revision、状态和检索状态。
- 批量上传显示逐条 accepted/rejected，不用前端循环伪装成服务端批量事务。

### 13.2 审核队列页

- 以 `manual_document_id` 为操作主键。
- 从人工详情接口读取候选正文/预览，不请求正式 `/v1/documents/{id}` 读取草稿。
- 批准、退回、撤回等动作调用 manual action，不能调用普通 document review/lifecycle 组合。
- 移除“操作人”输入框，显示当前登录主体。
- 显示 queued/building/validating/activating/active/failed/blocked，轮询 job 接口；激活前不得展示“已可检索”。
- 冻结 Git/PDF 不进入该页；这只是队列边界，不是删除语料。

### 13.3 登录

- 管理页面未登录时进入登录页；登录后返回原目标。
- 只提供登录、会话状态和退出，不提供切换用户。
- 401 引导重新登录；403 原样说明权限不足，不能只隐藏按钮。

---

## 14. OpenAPI 与生成类型纪律

新增/扩展接口必须先定义明确的 Pydantic request/response model，不能继续使用无约束的 `dict` / `additionalProperties: true`。

更新顺序固定为：

```powershell
python -m arkts_wiki.cli.serve --export-openapi schemas/openapi.json
npm run generate:api
python -m pytest tests/unit/test_openapi_export.py -q
npm run typecheck
```

- 禁止手改 `schemas/openapi.json`。
- 禁止手改 `web/api/generated.ts`。
- `/v1/search`、AI response/error schema 和现有文档读取契约不得因本功能漂移。
- OpenAPI 增加 Cookie security scheme、401/403/409/202 响应和发布任务强类型模型。
- 旧 `uploaded_by/actor/reviewer` 字段可暂时保留并标记 deprecated；服务端必须忽略或校验其与会话一致，绝不能信任。

---

## 15. 验收矩阵

以下是最低自动化验收，不得只用前端 mock 证明。

| ID | 必须证明 |
|---|---|
| AUTH-01 | upload/submit/publish/reject/withdraw/restore/retry/activate 无会话均为 401，权限不足为 403，且数据库、文件、任务和审计无业务变化；伪造 actor 不能改变真实审计主体 |
| AUTH-02 | 单管理员同时具备 editor/reviewer/release_manager，无需切换用户；注销、过期、撤销、Cookie/CSRF 行为正确 |
| UPL-01 | 单文件、直接文本、批量合法 Markdown 成功；严格 UTF-8、空白、超 1 MiB、路径穿越、控制字符、未登记 space、非法 enum/API Level/URL、秘密和 XSS 样本明确拒绝 |
| UPL-02 | draft 不出现在在线 documents/sections/chunks、总览、keyword/vector 或 AI；幂等重试不重复 revision/history |
| REV-01 | 队列只读真实 manual `in_review`；冻结 Git/PDF 为 0；草稿详情含服务端预览；非法状态边无变化；退回原因必填 |
| REV-02 | 已有旧 revision 在线时，新 draft/in_review 绝不泄露；批准激活后才切换到新 revision |
| PUB-01 | draft 直接 publish、跳过预览/审核、授权未批准、完全重复、两个审核者并发批准均被阻止或只产生一个幂等任务 |
| PUB-02 | 控制库中的批准历史、审计和持久任务同一事务；候选库中的知识事实与基础 FTS 同一事务；逐阶段故障注入不存在半个在线 release；HTTP 返回 202/job ID，不能提前声称 searchable |
| IDX-01 | 候选继承同一 rules/analyzer/retrieval/embedding profile；缓存只计算新增/变化输入，档案变化不串用缓存 |
| IDX-02 | staging、manifest、digest、facet/terms、vector count/IDs/shape/finite/L2 以及目标 chunks membership 全部通过后才能激活 |
| IDX-03 | 发布任务串行、同 revision 幂等、构建高水位明确、worker 崩溃后 lease 可恢复 |
| ACT-01 | 激活期间持续查询，每个响应只来自完整旧或完整新 bundle；Search、Library、capabilities、AI 和 release ID 一致 |
| SRCH-01 | 用唯一标题/正文标记验证 keyword 命中；总览计数和类别可达；正式阅读正文/revision/snapshot URL 正确；vector-only 命中 results 或 exploratory 且标记 vector；hybrid 命中 |
| AI-01 | 脚本化模型只通过 `wiki_search` 找到新人工文档并生成可解析引用；CI 不依赖真实 DeepSeek，另保留可选 live smoke |
| LIFE-01 | withdraw/deprecate/archive 激活后退出 keyword/vector/AI，历史和审计保留；restore 后恢复；新 revision 无孤儿 FTS/vector membership |
| ROL-01 | 构建、激活和 runtime swap 失败均保持旧 release；上线后可回滚完整 bundle 并恢复相同基线查询 |
| COMP-01 | 迁移前后现有文档数/content digest、冻结语料和既有搜索基线无非预期变化；OpenAPI freshness、后端全测、前端测试、E2E 和构建通过 |
| PERF-01 | 分别记录上传→审核、批准→可检索；当前约 196.8 秒偏差继续登记，不得把它写成满足 60 秒 |

建议测试分层：

- Unit：状态机、RBAC、元数据所有权、事务、幂等、VectorCache、staging、manifest 校验。
- Integration：小型知识库 + FakeEmbedder 完成 upload → review → candidate → activate → keyword/vector/AI。
- Regression：现有全量单测、40 条检索评测、发布/回滚和数据 digest。
- E2E：真实 HTTP + 浏览器完成登录、上传、审核、任务进度、检索与阅读引用。
- Live smoke（可选，不作为 CI 必需）：现有全量库、真实 embedding model 和 DeepSeek。

---

## 16. 实施顺序与完成清单

### 16.1 推荐顺序

1. 冻结现有数据库、release、OpenAPI 和检索回归基线；创建可恢复备份。
2. 增加 schema migration、认证/RBAC 与统一事务能力，默认关闭自动发布。
3. 修复 manual 队列、详情、预览、状态边和前端调用，先证明草稿隔离。
4. 增加持久 publication job/outbox、候选 knowledge snapshot 和 staging release 构建。
5. 加固 VectorCache 原子写与恢复，完成候选向量 membership 验证。
6. 增加 RuntimeRouter、原子切换和完整 bundle 回滚。
7. 解决第 10.1 节全局门禁前置，再开启真实全库自动发布。
8. 更新 OpenAPI、生成类型、前端任务进度与登录体验。
9. 跑完第 15 节测试和一次真实端到端演练。

### 16.2 可以宣告完成的唯一条件

- [ ] 真实 `in_review` 草稿可在审核队列查看并预览。
- [ ] 未登录/越权调用被服务端拒绝，actor 不可伪造。
- [ ] 草稿和候选 revision 在激活前不进入在线搜索、总览或 AI。
- [ ] 发布任务持久化、可观察、幂等、可恢复。
- [ ] 新候选生成匹配的 knowledge snapshot、关键词 sidecar、facet 和向量资产。
- [ ] 新 revision 的全部目标 chunk 位于 `vector_ids.json` 且向量校验通过。
- [ ] 候选通过门禁和关键词/向量/阅读冒烟后才原子切换。
- [ ] `/v1/search`、`/v1/documents/{id}` 和 `/v1/ai/ask` 均能使用新文档并返回同一 release。
- [ ] 构建/激活故障不改变在线结果，上一完整 release 可回滚。
- [ ] 撤回/废弃/归档/恢复在 keyword、vector 和 AI 中行为一致且历史保留。
- [ ] 当前冻结 Git/PDF 文档数量、正文和检索基线没有被本功能改写。
- [ ] OpenAPI、生成类型、后端测试、前端测试、E2E 与生产构建全部通过。
- [ ] MAN-010 的约 3 分钟偏差与任何全局发布豁免均被明确记录，没有伪报 P0 通过。

任一项未满足时，界面和 README 只能写“部分完成 / 索引待处理 / 发布受阻”，不得写“人工文档已完整上线”。

---

## 17. 预计涉及文件

主要修改范围：

- `src/arkts_wiki/service/manual.py`
- `src/arkts_wiki/service/admin.py`
- `src/arkts_wiki/service/http.py`
- `src/arkts_wiki/service/library.py`
- `src/arkts_wiki/service/search.py`（只用于可热切换代理，不改统一检索契约）
- `src/arkts_wiki/cli/serve.py`
- `src/arkts_wiki/cli/common.py`
- `src/arkts_wiki/index/builder.py`
- `src/arkts_wiki/index/embeddings.py`
- `src/arkts_wiki/index/backends/sqlite.py`
- `src/arkts_wiki/knowledge/schema.sql`
- `src/arkts_wiki/knowledge/store.py`
- `schemas/openapi.json`（只能重新导出）
- `web/api/client.ts`
- `web/api/generated.ts`（只能重新生成）
- `web/pages/ManualPage.tsx`
- `web/pages/ReviewPage.tsx`
- `web/App.tsx`
- 相关单元、集成、回归和 E2E 测试

建议新增独立模块：

- `src/arkts_wiki/service/auth.py`
- `src/arkts_wiki/service/publication.py`
- `src/arkts_wiki/service/runtime.py`
- `src/arkts_wiki/knowledge/migrations/`
- `web/auth/AuthProvider.tsx`
- `web/pages/LoginPage.tsx`

不得以“文件数太多”为理由把发布协调逻辑继续堆入 `http.py`；FastAPI 层必须保持薄封装。

---

## 18. 最终原则

人工投稿的审核与发布以 `manual_document_id + revision_id` 为主键，并且只能经过 `ManualDocumentService` 与发布协调器。`document_id` 是成功激活后供阅读、搜索和 AI 引用的知识标识，不能拿它绕过人工状态机。

**“写进 SQLite”不是完成，“生成一个向量文件”也不是完成。只有知识快照、关键词索引、向量资产、能力声明和运行时服务属于同一已验证 release，并且原搜索与 AI 能稳定命中、失败可回滚，才算完成。**
