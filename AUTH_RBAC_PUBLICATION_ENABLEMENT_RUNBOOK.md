# 认证、RBAC 与人工文档发布正式启用实施手册

> 状态：已完成（2026-08-11）
>
> 基线日期：2026-08-11
>
> 适用目录：`D:\Wiki`
>
> 上位准则：`MANUAL_DOCUMENT_IMPLEMENTATION_GUIDE.md`
> 目标：以可备份、可验证、可回滚的方式，把已完成的后端认证、RBAC、人工文档候选发布能力接入前端并正式启用；不得改写冻结 Git/PDF 正文，不得破坏既有搜索、阅读、目录和 AI 契约。

## 1. 完成定义

只有同时满足以下条件，任务才可标记为完成：

- 管理员可以登录、检查会话并注销；不存在用户切换或身份冒充功能。
- `/manual` 与 `/admin/review` 受登录保护；未登录写操作返回 401，越权返回 403，非可信 Origin 写操作返回 403。
- 编辑者上传 UTF-8 Markdown 后只产生隔离草稿；草稿不会出现在总览、搜索、阅读或 AI 证据中。
- 审核队列只显示 `manual_documents`，不显示冻结 Git/PDF 语料；所有操作以 `manual_document_id` 为主键。
- 批准发布返回 202 和持久任务 ID，前端能显示 queued/building/validating/activating/active/failed/blocked，并能对可重试失败发起 retry。
- 首个 managed RuntimeBundle 同时包含 `knowledge.db`、关键词/facet、向量、capabilities 和 manifest；四项门禁 `validation_passed/build_ok/quality_ok/publishable` 全部为 true。
- registry 恰有一个 `is_active=1` 的 verified managed release，服务不再依赖显式 `--release` 回放启动。
- 新人工文档能被原 `/v1/search`、`/v1/documents/{id}` 与 `/v1/ai/ask` 使用，三者报告同一 release。
- 构建失败不改变在线结果；上线后可回滚上一完整 RuntimeBundle。
- 数据库迁移前后的冻结事实计数和摘要不变；现有自动化测试、前端构建与浏览器冒烟全部通过。

## 2. 明确边界

本次只做：

- 前端登录、会话、退出和管理路由守卫。
- 前端上传、批量上传、人工审核、发布任务和重试适配。
- `knowledge-1.0.0 → knowledge-1.1.0` 原地、带备份迁移。
- 本地单管理员凭据配置。
- 首个 verified managed release 的 bootstrap、激活和 Worker 启用。
- 上线、增量发布、搜索/阅读/AI 和恢复验证。

本次不得：

- 删除、重写或批量“审批”冻结 Git/PDF 正文。
- 伪造来源 URL、commit、时间、人工 revision 或授权事实。
- 将 `validation_passed`、`build_ok`、`quality_ok` 或 `publishable` 强制改为 true。
- 原地覆盖活动 release 的数据库、facet 或向量文件。
- 把管理员明文密码、Cookie、会话令牌或 API Key 写入 Git、日志、本文档或测试快照。
- 修改现有 `/v1/search`、公开阅读、目录或 AI 问答的对外语义。

## 3. 当前事实快照

### 3.1 数据库与运行状态

| 项目 | 当前值 |
|---|---|
| 控制库 | `D:\Wiki\work\knowledge.db` |
| 文件大小 | 2,322,747,392 bytes |
| 当前 schema | `knowledge-1.0.0` |
| 目标 schema | `knowledge-1.1.0` |
| documents | 10,619 |
| chunks | 164,631 |
| symbols | 26,259 |
| index_releases | 4 |
| audit_events | 11 |
| 事实摘要 | `7d8a3883b3935b7494cea97cdd2eb12851fd7617ef938ae06fadd0164be0481b` |
| D 盘可用空间（核查时） | 约 205 GB |
| 前端 | Vite，`127.0.0.1:4173` |
| 后端 | Python，`127.0.0.1:8000` |

迁移只新增 `auth_sessions`、`publication_jobs`、`manual_publications`、`schema_migrations`，不重建文档或向量。

### 3.2 Release 状态

以下四个 release 均为 legacy manifest，且全部 `validation_passed=0`、`is_active=0`：

- `rel-68a9203b78e570c4`
- `rel-78d5e34a333de413`
- `rel-a3eee36d17bf26c8`
- `rel-e29025df38c1a453`

当前进程显式回放 `rel-e29025df38c1a453`；它能服务搜索，但不是 registry active，也不是可作为正式上线证明的 managed release。现有向量档案为 `BAAI/bge-small-zh-v1.5`、512 维、L2 normalization、`input_chars=512`、164,631 条向量。

### 3.3 当前前端缺口

- 生成的 TypeScript OpenAPI 类型落后于 `schemas/openapi.json`。
- 没有登录页、会话 Provider、路由守卫或注销入口。
- 人工上传仍把客户端作者误当 `uploaded_by`，批量上传仍由前端逐项循环。
- 审核页仍读取正式 document、调用普通 document review/lifecycle，并允许输入伪造 actor。
- 审核页仍显示“服务端权限契约尚未实现”的过期警告。
- AI 问答可以匿名使用，但“保存草稿”已是受保护写操作，前端尚未区分。

## 4. 全程不变式

1. 公开搜索、阅读、总览、来源目录和 AI 问答保持免登录。
2. 人工草稿、审核、发布任务、AI 草稿保存和所有管理写操作必须使用服务端会话。
3. 上传人、审核人、操作人只来自会话；`metadata.author` 只是文档作者。
4. 候选未激活前，在线 RuntimeBundle、release ID 和查询结果保持不变。
5. Search、Library、AI、capabilities 和向量必须来自同一个 RuntimeBundle。
6. 任一阶段失败都停止推进，不跨过阶段门禁，不用“临时强制通过”掩盖失败。

## 5. 实施阶段与门禁

### 阶段 A：代码与基线冻结

操作：

1. 记录 `git status --short --branch`，保留用户已有改动，不做 reset/checkout。
2. 记录数据库文件大小、时间、schema、事实计数、事实摘要和 release registry。
3. 记录 `/v1/capabilities`、`/v1/overview`、固定 `@Builder` 搜索的 release ID 与命中 ID。
4. 运行当前后端与前端测试，形成修改前基线。

门禁 G0：能够重复取得同一事实摘要；磁盘足够容纳额外人工备份、迁移内建备份、候选 knowledge snapshot、索引和向量；工作区的无关改动已识别。

### 阶段 B：前端认证与人工发布适配

固定顺序：

1. 从 FastAPI 重新导出 `schemas/openapi.json`。
2. 执行 `npm run generate:api`，只通过生成器更新 `web/api/generated.ts`。
3. 在 `web/api/client.ts` 增加 login/session/logout、batch upload、publish jobs list/detail/retry；保持同源相对 URL 和 Cookie credentials。
4. 新增 `AuthProvider`、`RequireAuth` 和 `/login`；登录成功返回原目标；401 重新登录，403 原样说明权限不足。
5. AppLayout 显示当前 principal 与退出入口，不提供用户切换。
6. `/manual` 删除客户端 actor/uploaded_by，自由作者只写入 metadata；授权默认 pending；批量调用真实 batch endpoint；API Level 使用数字数组。
7. `/admin/review` 以 `manual_document_id` 为主键；详情读取 manual detail；操作调用 manual action；publish 提交授权决定与依据；展示并轮询 job。
8. AI 页面继续允许匿名问答；未登录保存草稿时引导登录，已登录才提交。
9. 增加登录、401/403、批量、草稿隔离、202/job、失败重试与“激活前不可检索”测试。

门禁 G1：OpenAPI freshness、`npm run typecheck`、`npm test`、`npm run build` 全部通过；旧公开页面无回归；未登录管理页会跳转登录。

### 阶段 C：停机、外部备份与 schema 迁移

执行前必须关闭端口 8000 的后端和 publication Worker；前端可保持运行，但不得再产生 API 写入。再次确认没有 SQLite 写入者。

先运行只读 dry-run：

```powershell
python -m arkts_wiki.cli.migrate --db work/knowledge.db
```

2.32 GB 数据库的完整事实核对可能超过一分钟，不能用 60 秒误判为失败。dry-run 必须报告：

- `found_version=knowledge-1.0.0`
- `target_version=knowledge-1.1.0`
- `required=true`
- 上述计数和事实摘要与第 3.1 节一致

在 `work/backups/pre-auth-rbac-rollout/` 创建额外一致性备份并完成 `PRAGMA integrity_check`；随后执行正式迁移：

```powershell
python -m arkts_wiki.cli.migrate `
  --db work/knowledge.db `
  --backup-dir work/backups/schema-migrations `
  --apply
```

迁移工具还会创建 `knowledge.before-knowledge-1.1.0.<UTC>.db`，在事务前后检查完整性和事实摘要。

门禁 G2：schema 为 `knowledge-1.1.0`；四张新增表存在；documents/chunks/symbols/release/audit 计数和事实摘要不变；重复 dry-run 显示 `required=false`。

回滚：事务内部失败由迁移器自动 rollback；提交后校验失败则保持服务停止，使用迁移前一致性备份人工恢复。release rollback 不能代替 schema 恢复。

### 阶段 D：管理员凭据与安全配置

管理员密码必须由操作人交互输入，不在命令参数、聊天日志或仓库文件中出现：

```powershell
python -m arkts_wiki.cli.auth hash-password
```

本机 HTTP 验证环境：

```powershell
$env:ARKTS_WIKI_ADMIN_PASSWORD_HASH = "<交互命令输出的完整 scrypt 哈希>"
$env:ARKTS_WIKI_ADMIN_USER = "admin"
$env:ARKTS_WIKI_TRUSTED_ORIGINS = "http://127.0.0.1:4173"
$env:ARKTS_WIKI_COOKIE_SECURE = "0"
```

生产必须使用 HTTPS、保持 Secure Cookie 开启，并把 trusted origins 设置为实际同源地址。建议由服务管理器或密钥管理系统注入哈希，不写 `.env` 入库。

先以显式 legacy replay、不开 Worker 的方式启动新后端验证认证和只读兼容：

```powershell
python -m arkts_wiki.cli.serve `
  --db work/knowledge.db `
  --work work `
  --release rel-e29025df38c1a453 `
  --port 8000 `
  --ai
```

若没有 `DEEPSEEK_API_KEY`，本阶段省略 `--ai`，不得用假密钥启动。

门禁 G3：登录成功并收到 HttpOnly/SameSite=Strict Cookie；session/注销有效；未登录写入 401、错误 Origin 403；公开搜索、阅读、总览仍正常。

### 阶段 E：解决全库发布门禁

当前阻断不是新增人工文档造成的，主要是冻结基线缺少来源 URL、commit 时间、抓取时间，以及 PDF/file source 被错误映射为 manual_external 后缺少人工 revision。只允许二选一：

#### 路径 E1：真实元数据/来源分类修复（首选）

- 只从已经存在的 repository、snapshot、manifest、文件来源登记和可验证上游事实补齐。
- 修正错误来源分类可以改治理元数据，但不得改正文、伪造 revision 或凭空生成日期。
- Git 事实来源固定为本地仓库的 `origin` 与 `work/snapshots/*/snapshot.json` 中的 commit、`source_commit_committed_at`、`created_at`；三方事实冲突时拒绝 apply。
- 冻结 PDF 使用新增的、只作加法的 `file_external` 类型，条件必填为 `upstream_url + fetched_at`，不再伪装为需要人工 revision 的 `manual_external`。该类型必须同步进入 SearchResponse schema、服务端枚举、SRS 和 Architecture。
- PDF URL 绑定官方 Gitee release `ArkTS-spec-1.2.0-alpha-20250307` 的四个实际附件；只有远端下载 SHA-256 与本地冻结文件一致时才标记 resolved。
- repair 默认 dry-run；`--apply` 前自动做 SQLite 一致性备份，更新在单事务内完成并写审计；正文、document/revision/chunk/symbol ID 摘要必须保持不变。
- 修复后全量构建，要求 `blocking_issues=[]`。

#### 路径 E2：精确绑定基线摘要的显式豁免

只有 E1 无法在不伪造事实的前提下完成时才可采用，并且必须：

- 由项目负责人明确批准，记录在 SRS、Architecture、审计和本实施记录中。
- 绑定基线 knowledge digest 与每类历史阻断的精确数量和样本摘要。
- manifest 分离 `inherited_blocking_issues` 与 `new_blocking_issues`。
- 只在 `new_blocking_issues=[]` 时允许 publishable；历史缺口继续在 UI/gap notices 展示。
- 任何 digest、规则或阻断数量变化都使豁免失效。

门禁 G4：路径与依据已记录；没有伪造事实；能够构建 `new_blocking_issues=[]` 的候选。未经 G4 不得启动 publication Worker。

### 阶段 F：首个 managed RuntimeBundle bootstrap

Provenance repair 会有意改变治理元数据和 knowledge digest，因此旧 `rel-e29025df38c1a453` 的登记摘要不再与修复后的控制库相同，绝不能放宽摘要校验继续把它当 parent。固定桥接顺序如下：

1. repair 完成后运行标准 `release build --embed`，用向量缓存构建并登记一个 `validation_passed=true`、摘要匹配修复后数据库的新 legacy release。
2. 离线执行标准 `release activate` 激活该桥接 release；再次确认恰有一个 active，manifest 与数据库摘要一致。
3. 以这个新桥接 release 为显式 parent 执行 `release bootstrap-managed`。bootstrap 使用 SQLite backup 创建正式知识投影，剔除会话、任务、registry、未发布 manual、私有 AI/查询/反馈/评测等控制面数据。
4. bootstrap 在 `.building` 中使用相同 IndexBuilder、父 embedding profile 和全局 VectorCache 构建；不得直接写最终 release 目录。
5. 验证 manifest、asset size/SHA-256、knowledge digest、关键词/facet 行数、vector IDs/shape/finite/L2；四项门禁全 true 后才原子 promote。
6. 先不带 `--activate` 构建/验证；服务保持停止，人工核对结果后再以相同输入带 `--activate` 原子提交 registry 与审计。
7. 重启时不再传 `--release`，确认服务从 registry 装配首个 managed RuntimeBundle。
8. 之后再用已登录管理员上传“人工文档发布使用说明”，提交、批准并让服务内 `--publication-worker` 完成第一个真实增量 successor；不得用独立 `cli.publish run` 代替 RuntimeRouter 激活。

门禁 G5：仅有一条 `is_active=1`；它是 managed release，四项门禁全 true；旧 release/在线查询在候选失败时未改变；固定检索基线无非预期回退。

### 阶段 G：开启 Worker 与端到端验收

正式启动：

```powershell
python -m arkts_wiki.cli.serve `
  --db work/knowledge.db `
  --work work `
  --port 8000 `
  --publication-worker `
  --ai
```

验收一篇新增或修订 Markdown：

1. 登录。
2. 上传并预览，确认搜索/总览/AI 不可见。
3. 提交审核，审核队列只出现该 manual 草稿。
4. 批准发布，观察 202/job 的完整阶段。
5. 激活后用唯一标题和正文分别验证 keyword、vector/hybrid、阅读页与 AI 引用。
6. 验证 revision、document、chunk、snapshot URL 与 release ID 一致。
7. 执行一次撤回或归档候选并确认退出搜索，再恢复并确认重新进入。

门禁 G6：端到端闭环成功；后端全测、OpenAPI freshness、前端 typecheck/test/E2E/build 和浏览器冒烟全部通过。

## 6. 回滚与故障处理

| 故障阶段 | 必须行为 |
|---|---|
| 前端改动失败 | 保留后端旧进程；回退本次明确的前端增量，不触碰用户其它改动 |
| 迁移事务失败 | 由 SQLite 事务自动回滚；验证旧 schema 和事实摘要后再决定是否重试 |
| 迁移提交后校验失败 | 停止服务，从迁移前一致性备份恢复整个控制库 |
| 新后端启动失败 | 不启动 Worker；修复配置或在应急只读模式显式 replay legacy release |
| 候选构建/向量/门禁失败 | job 标记 failed/blocked，保留结构化错误和 staging 证据，旧 runtime 不变 |
| 激活临界区失败 | registry 与 runtime 一起恢复旧 bundle，不留下“指针新、对象旧”状态 |
| 新 release 上线后异常 | 原子切换上一完整 RuntimeBundle；保留人工 revision、job、审计与候选资产 |
| Worker 崩溃 | 依赖持久 lease 超时幂等重领；不得重复激活同一 revision |

任何回滚都不得删除人工原件、修订历史、任务和审计；任何失败都不得通过改布尔门禁掩盖。

## 7. 验收矩阵

| 类别 | 必须通过 |
|---|---|
| 数据 | schema 1.1.0；基线事实摘要/计数不变；新增控制表完整 |
| 认证 | login/session/logout、过期/撤销、HttpOnly/SameSite、Origin、401/403 |
| 上传 | 单文件、文本、真实 batch；非法编码/路径/大小/元数据/秘密明确拒绝 |
| 隔离 | draft/in_review 不进入 documents/总览/search/vector/AI |
| 审核 | 队列仅 manual；详情可预览；actor 不可伪造；非法状态边 409 |
| 发布 | 202/job、幂等、持久恢复、阶段可观察、失败不改 active |
| 索引 | 同一 analyzer/retrieval/embedding profile；只嵌入新增/变化输入 |
| 激活 | Search/Library/AI/capabilities 同 release；查询只见完整旧或完整新 bundle |
| 生命周期 | withdraw/deprecate/archive/restore 在 keyword/vector/AI 中一致 |
| 回归 | Python 全测、OpenAPI freshness、TS 类型、Vitest、E2E、Vite build、固定搜索基线 |
| 性能 | 全量 bootstrap 以约 20 分钟为预期窗口；单文档增量单独计时，不混为同一指标 |

## 8. 执行记录

| 阶段 | 状态 | 证据/结果 |
|---|---|---|
| A 基线冻结 | 已完成 | schema/计数/facts SHA-256/release/磁盘已记录；在线基线为 `rel-e29025df38c1a453`，总览 6,623 篇逻辑文档/10,619 条记录；`@Builder` 前 5 个 chunk：`03fe376c11a0acc85dba4dc2`、`3db176cdb28dd6c2b374a7f3`、`5db7a57e14c995201be7ce98`、`ad1c8fe7ccec5d8adbf90807`、`3a9a695dc4a0c677d6b7bcee` |
| B 前端适配 | 已完成 | OpenAPI 类型已生成；最终复验 `npm run typecheck` 通过；Vitest 7 files/18 tests 通过；Playwright 23 passed/1 skipped（跳过项为需真实部署库的 RBAC probe）；`npm run build` 通过，仅有 >500 KiB chunk 非阻断警告；已修复审核选择竞态、revision 绑定、跨文档表单污染、AI 登录后临时答案恢复、上传旧结果误提交，以及人工上传 `doc_type` 的前后端枚举映射（`howto/reference/explanation/sample` 等） |
| C 数据库迁移 | 已完成 | 2026-08-11；旧后端停止且 8000 端口释放；额外一致性备份 `work/backups/pre-auth-rbac-rollout/20260811T045820Z/knowledge.pre-auth-rbac.db`，2,322,747,392 bytes，SHA-256 `48a2590426097a04e9cf112e31307b3fa7c8091fd857e710051dae689d5ccb2d`，integrity=ok；迁移备份 `work/backups/schema-migrations/knowledge.before-knowledge-1.1.0.20260811T050010Z.db`；schema 已从 `knowledge-1.0.0` 迁移到 `knowledge-1.1.0`，四张控制表存在，迁移前后 facts SHA-256 均为 `7d8a3883b3935b7494cea97cdd2eb12851fd7617ef938ae06fadd0164be0481b`，重复 dry-run 显示 `required=false` |
| D 管理员配置 | 已完成 | 本机单管理员 `admin` 的最终临时密码在验收后已轮换，旧密码返回 401，所有旧会话已撤销；Windows 用户环境仅持久化 scrypt 哈希；trusted origins 为 `127.0.0.1:4173` 与 `localhost:4173`，本机 HTTP 验证环境 `COOKIE_SECURE=0`；明文未写入仓库、文档或日志，生产部署必须改用 HTTPS/Secure Cookie 并再次轮换密码 |
| E 全库门禁 | 已完成 | 迁移后 dry-run 再次验证 11 snapshots、Git mirrors 与 4 个 PDF SHA-256；正式修复备份 `work/backups/provenance-repair/knowledge.before-provenance-repair.20260811T050628.573422Z.db`；evidence `10823e901422659abe881d841260140e07bfc4083d8ce6a82e36ab67a8f9672b`，audit `audit-0ac53a72cc80f324f42c0874`；immutable digest 修复前后均为 `3d18cd061dea8936ccae89fb19aa86cb7424cd2b0c31f2ca27457f2d37b8eee7`，post-integrity/idempotency 通过；重复 dry-run 显示 `required=false` |
| F managed bootstrap | 已完成 | 首次桥接构建因统一行模型缺少 `source_commit_committed_at` 字段而正确拦截 `rel-8d179909d6365abb`，计数 190,091 与 163,832 Git chunks + 26,259 Git symbols 完全一致；完成最小字段映射修复并新增真实缺失仍拦截的测试，46 项定向测试通过、真实库只读门禁 `issues={}`；重构建 `rel-8d179909d6365abb` 通过且 164,631 向量全复用/0 重算，激活为唯一 bridge；随后 `bootstrap-managed --activate` 生成并激活 `rel-4dc20316334837af`（bootstrap `bootstrap-8541dc14449a28468ce4b731`），parent 为 bridge，`validation_passed/build_ok/quality_ok/publishable=true`、blocking=[]、bundle integrity=ok、无控制/私有表，registry 恰有一个 active |
| G 上线验收 | 已完成 | registry 驱动的认证/RBAC/AI/publication-worker 服务已运行；真实人工文档已完成草稿隔离、审核、发布、撤回、恢复、关键词/向量/混合检索、公开阅读及 AI 引用闭环；最终唯一活动版本为 `rel-416d827adc068932`，完整结果见第 9 节 |

每完成一个阶段，必须在本表记录时间、命令、release/job ID、测试结果与任何偏差。未通过当前门禁时，下一阶段保持“未开始”。

## 9. 实际上线结果

### 9.1 服务启动与运行修复

- 服务按 registry 启动，不传显式 `--release`，同时启用 `--publication-worker --ai`。
- 首次 managed 启动暴露出隔离 bundle 不含控制表 `source_gaps` 的问题；现已改为从控制库读取 gap notices，并分别注入初始 RuntimeBundle 与候选切换 RuntimeBundle。对应启动/切换回归测试 5 项全部通过，runtime bundle 仍不包含控制表。
- 新增 `scripts/start_local_wiki.ps1`。该脚本不保存或打印密码/API Key，只从 Windows 用户环境读取已经配置的哈希、可信 Origin、Cookie 策略和 DeepSeek Key，以隐藏窗口启动本地服务、Worker 与 AI，并写入运行日志和 PID。
- 最终监听：前端 `127.0.0.1:4173`，后端 `127.0.0.1:8000`；最终活动 release 为 `rel-416d827adc068932`。

### 9.2 认证与 RBAC 验收

- `login → session → logout → session-after-logout` 实测状态码为 `200 → 200 → 200 → 401`。
- 密码轮换后，旧密码返回 401，新密码返回 200；轮换时撤销全部旧管理员会话，验证结束后的临时测试会话也已注销。
- Session Cookie 实测 `HttpOnly=true`、`SameSite=Strict`；本机 HTTP 环境按设计为 `Secure=false`。部署到 HTTPS 服务器前必须设置 `ARKTS_WIKI_COOKIE_SECURE=1` 并把真实前端 Origin 写入 `ARKTS_WIKI_TRUSTED_ORIGINS`。
- 未认证人工写入返回 401，已认证但非可信 Origin 的写入返回 403；上传人、审核人和发布人均取自服务端 HttpOnly 会话，页面没有 actor/用户切换输入。

### 9.3 真实人工文档发布闭环

验收内容：`人工文档发布使用说明`。

| 对象 | ID |
|---|---|
| manual document | `2ca723238a1a3cf8499f8b35` |
| document | `0a9c411a449fc326b102364f` |
| revision | `f930bc5c118dac5337fc5c21` |
| 发布任务 | `publish-job-724e76ae85883b42a8ab3acf` |
| 撤回任务 | `lifecycle-job-0ec0bfe364709d37e788d3af` |
| 恢复任务 | `lifecycle-job-80e967adb66fbeb5e6841259` |

实测过程：

1. 草稿与审核中状态下，唯一标记 `ZK-WIKI-20260811` 的搜索结果为 0，总览保持 6,623 篇逻辑文档/10,619 条记录，活动版本保持 `rel-4dc20316334837af`。
2. 发布任务激活 `rel-0f37e1f9b379f0ab`：目标切片 3，`vectors_embedded=3`、`vectors_reused=164631`，总切片/向量 164,634，四项发布门禁全部通过。任务从 worker 领取到 active 用时约 4 分 58 秒，其中 index builder 阶段约 3 分钟；这不是全量重建。
3. 发布后总览变为 6,624 篇逻辑文档/10,620 条记录；唯一标记的 keyword、正文语义的 vector、keyword+vector hybrid 均命中同一 document/revision/chunk；公开阅读页可还原 3 个章节。
4. AI 实测回答引用该文档 3 个切片，并明确复述草稿、审核、批准与 RuntimeBundle 机制；AI、Search、Library 和 capabilities 均使用同一活动 release。
5. 撤回任务激活 `rel-5d339fa325302214`：目标切片 0，`vectors_embedded=0`、`vectors_reused=164631`；唯一标记退出正式搜索，`searchable=false`。
6. 恢复构建期间，线上仍完整服务撤回版本 `rel-5d339fa325302214` 且结果为 0，没有半激活状态。
7. 恢复任务激活最终版本 `rel-416d827adc068932`：目标切片 3，`vectors_embedded=0`、`vectors_reused=164634`；唯一标记重新进入 keyword/vector/hybrid，公开阅读与 AI 引用恢复。
8. 固定 `@Builder` 前 5 个 chunk ID 在最终版本中与基线逐项一致，证明冻结 Git/PDF 语料的既有检索结果没有被人工发布流程改写。

### 9.4 最终自动化门禁

- Python：`tests/unit` 全量 811 项通过；`compileall` 通过；本次新增认证、迁移、发布、provenance、runtime 与文档链接解析文件的针对性 Ruff 检查通过。
- OpenAPI：重新从 FastAPI 导出 `schemas/openapi.json`，重新生成 TypeScript API 类型，生成后 `npm run typecheck` 通过。
- 前端：Vitest 10 files/24 tests 通过；Playwright 单 worker 复验 24 passed/1 skipped；生产构建通过。唯一提示是主 JS chunk 大于 500 KiB，为既有非阻断拆包建议。
- 仓库：`git diff --check` 通过（仅 Windows 的 LF/CRLF 提示）；未 reset、checkout 或覆盖用户已有修改。
- 运行：发布、撤回、恢复三个任务均 `attempts=1`、`status=active`、无错误码；registry 恰有一个 `is_active=1` release。

### 9.5 备份与不可变事实

- 外部一致性备份：`work/backups/pre-auth-rbac-rollout/20260811T045820Z/knowledge.pre-auth-rbac.db`。
- schema 迁移备份：`work/backups/schema-migrations/knowledge.before-knowledge-1.1.0.20260811T050010Z.db`。
- provenance 修复备份：`work/backups/provenance-repair/knowledge.before-provenance-repair.20260811T050628.573422Z.db`。
- 最终迁移 dry-run 报告 `found_version=target_version=knowledge-1.1.0`、`required=false`、`integrity_ok`；冻结控制库仍为 10,619 documents、164,631 chunks、26,259 symbols，新增人工文档只通过受控 publication snapshot 进入活动 RuntimeBundle。
- schema 迁移没有重建正文或向量；provenance 修复前后不可变事实摘要一致。人工发布使用候选快照和完整 RuntimeBundle 原子切换，失败不会改写活动 bundle。

### 9.6 冻结语料治理提示关闭

- 历史来源缺口 `8ee81925b3cc66cc` 已通过 `AdminService.close_source_gap` 关闭，操作人 `admin`、审计动作 `gap.close`、结果 `ok`，关闭时间为 `2026-08-11T14:37:12.415450+08:00`。关闭依据是来源元数据已修复且活动版本 `rel-416d827adc068932` 的验证、构建、质量与可发布门禁全部通过，不是仅凭“语料冻结”直接消除记录。
- `/v1/catalog/health` 现返回 `corpus_mode=frozen`、`frozen_documents=10619`，`/v1/catalog/gaps?status=open` 返回空数组；冻结 Git/PDF 的 10,619 条文档仍保持不变。
- 历史 `license_status=unregistered` 与 `review_status=unreviewed` 合计 21,238 个状态字段，在全冻结语料下改为信息提示，不再被误计为 21,238 篇阻断文档；真实缺失来源、拒绝/待定治理状态或新开放缺口仍会显示红色阻断。
- 后端重启后搜索响应的 `gap_notices` 为空；固定 `@Builder` 前 5 个 chunk ID 与基线逐项一致，证明本次只关闭治理提示并调整健康页语义，没有重建或改写正文、切片和向量。

### 9.7 文档内相对链接恢复

- 新增公开只读接口 `POST /v1/documents/{document_id}/resolve-links`。每篇文档把 Markdown AST 中的唯一链接一次提交，服务端按当前活动 RuntimeBundle 的 `repo_path + file_path` 做 POSIX 路径规范化和精确查询，不使用标题搜索或相似度猜测，也不会产生逐链接 N+1 查询。
- 命中目标时返回 Wiki 内部 `/documents/{document_id}`；未收录或路径重复时保留可信冻结 commit 的上游地址并明确标注；危险协议、协议相对地址、控制字符、反斜杠和越出仓库根目录的路径不可点击，任何状态都不再回退为 `href="#"`。接口限制单批 1,000 个链接、单链接 4,096 字符。
- ArkUI 文档 `287f658453ea2c7a80edf8b8` 实测 334 个唯一链接：292 个精确命中内部文档、42 个真实未收录；批量解析约 0.016 秒。浏览器实测 `Introduction to ArkUI` 跳转到内部文档 `5f54d08342ae958be263e0b3`，未收录示例显示“Wiki 未收录，打开上游原文”。
- 本次没有修改数据库结构、冻结正文、切片、向量或活动 release。固定 `@Builder` 前 5 个 chunk ID 与基线一致。跨文档 fragment 会随目标文档 URL 保留；若以后要求精确定位原文标题锚点，需要另行摄取 `source_anchor`，当前 ArkUI 索引页不含此类 fragment。
