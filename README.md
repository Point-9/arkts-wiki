# ArkTS Wiki

面向 ArkTS / ArkUI 开发者的可检索、可追溯知识库与 AI 助手。公开文档语料收敛到
OpenHarmony 官方 `docs/zh-cn` 的固定 commit；API 符号索引独立保留。搜索结果都能定位到
固定 commit、文件路径与行号，避免来源随上游更新而漂移。

- 需求规格：[ARKTS_WIKI_SRS.md](ARKTS_WIKI_SRS.md)（v2.0）
- 架构与实施记录：[ARCHITECTURE.md](ARCHITECTURE.md)（v1.4）
- 中文主语料精简实施记录：[CORPUS_CONSOLIDATION_IMPLEMENTATION_GUIDE.md](CORPUS_CONSOLIDATION_IMPLEMENTATION_GUIDE.md)
- 固定 commit 全量中文语料补摄取记录：[FULL_ZH_CORPUS_REFRESH_IMPLEMENTATION_GUIDE.md](FULL_ZH_CORPUS_REFRESH_IMPLEMENTATION_GUIDE.md)
- 人工文档闭环设计：[MANUAL_DOCUMENT_IMPLEMENTATION_GUIDE.md](MANUAL_DOCUMENT_IMPLEMENTATION_GUIDE.md)
- 认证、RBAC 与发布启用手册：[AUTH_RBAC_PUBLICATION_ENABLEMENT_RUNBOOK.md](AUTH_RBAC_PUBLICATION_ENABLEMENT_RUNBOOK.md)
- 对外 HTTP 契约：[schemas/openapi.json](schemas/openapi.json)

## 核心能力

- 两层文档总览、全文阅读、站内链接解析与固定上游来源跳转。
- 中文关键词、API 符号和语义向量三通道检索，结果按文档折叠并保留命中章节。
- DeepSeek 驱动的 RAG 助手，回答附带 Wiki 证据，模型只开放只读检索工具。
- 服务端会话认证与能力型 RBAC；支持上传、审核、发布、撤回和恢复人工文档。
- 不可变 RuntimeBundle 发布：先构建并验证候选版本，再原子切换活动版本。

## 技术栈

| 范围 | 技术 |
|---|---|
| 前端 | React 19、TypeScript、Vite、React Router、React Markdown |
| 后端 | Python 3.12、FastAPI、Uvicorn |
| 数据与检索 | SQLite、FTS5、jieba、BM25、RRF、NumPy；可选 OpenSearch |
| 语义检索 | FastEmbed / ONNX、`BAAI/bge-small-zh-v1.5`、内容寻址向量缓存 |
| AI | DeepSeek Chat、RAG、SSE 流式响应与证据引用 |
| 安全与质量 | HttpOnly Cookie、scrypt、RBAC、Pytest、Vitest、Playwright |

## 现状

后端（L0—L5）基础功能、认证/RBAC 与人工文档发布闭环已启用，并由自动化测试覆盖。
截至 2026-08-12 的本地验证快照，活动 RuntimeBundle 为 `rel-9c69b94644a887df`，
公开文档投影包含固定 commit 下全部 9,247 篇
`zh-cn/**` Markdown 和 1 篇已发布人工文档，同时保留 26,259 个 API 符号。
前端（L6，附录 C 九个页面）已完成基础实现，并通过类型检查、组件测试、生产构建与浏览器硬规则验收。

| 层 | 内容 | 状态 |
|---|---|---|
| L1—L3 摄取与知识 | 控制库保留冻结证据；活动公开投影为 9,248 文档 / 103,840 切片 / 26,259 符号 | 已完成 |
| L4 索引 | SQLite FTS5 + OpenSearch 双后端、关键词/符号/语义三通道、特征重排 | 已完成 |
| L5 服务 | 统一检索、AI 助手、文档读取、总览、目录、治理、认证/RBAC、人工文档上传与发布 | **已启用** |
| L6 应用 | 搜索、文档、AI、符号、人工录入、审核、来源、规则/发布、缺口/健康度九个页面 | **已完成** |

搜索响应使用 `search-contract-2.1.0`：用户可见的文档类结果按 `document_id` 折叠，同一文档只展示重排最高的代表切片；卡片中的“本次命中 N 处”只统计本次已观测且进入同一结果区域的该文档切片。符号结果继续按 `symbol_id` 独立展示。公开搜索的 Top-K、`eligible_observed` 和 `has_more` 均按折叠后的文档级集合计算；AI 内部证据查询仍保留同一文档的多个相关切片，避免跨章节信息丢失。

检索质量（`retrieval-0.5.0-m1`，40 条评测用例）：

| 指标 | 数值 |
|---|---:|
| Hit@1 / Hit@3 / Hit@5 | 0.7941 / 0.9412 / 0.9412 |
| MRR | 0.8627 |
| 来源可追溯率 | 1.0 |
| 正确无结果率 / 错误零结果率 | 1.0 / 0.0294 |

标注为机器构造的临时标注（`provisional_machine`），按 SRS §11 不得用于 P0 验收。

## 运行

```bash
pip install -e ".[dev,http,semantic,opensearch]"
python -m pytest tests                       # 包含耗时回归与外部依赖用例
```

检索与 AI 需要本地知识库与发布资产（`work/`，未纳入版本控制，见下方"数据不在仓库里"）：

首次新建知识库：

```bash
python -m arkts_wiki.cli.ingest --db work/knowledge.db    # 构建知识库
python -m arkts_wiki.cli.release --db work/knowledge.db --work work build --embed
python -m arkts_wiki.cli.release --db work/knowledge.db --work work activate --release <上一步输出的_release_id>
```

从既有 `knowledge-1.0.0` 升级时，必须先停止后端和 Worker，完成额外备份并确认没有写入者；
不得先用新代码运行 ingest/release/serve：

```bash
python -m arkts_wiki.cli.migrate --db work/knowledge.db    # 只读 dry-run
python -m arkts_wiki.cli.migrate --db work/knowledge.db --backup-dir work/backups/schema-migrations --apply
python -m arkts_wiki.cli.release --db work/knowledge.db --work work list
# 若 list 没有 active release，从已验证的发布中选择一个激活：
python -m arkts_wiki.cli.release --db work/knowledge.db --work work activate --release <verified_release_id>
```

首次部署管理员凭据时，运行 `python -m arkts_wiki.cli.auth hash-password`，
并复制它输出的 scrypt 哈希。

Windows PowerShell 本地开发启动示例（HTTP 本地环境才可关闭 Secure Cookie）：

```powershell
$env:ARKTS_WIKI_ADMIN_PASSWORD_HASH = "<上一步输出的哈希>"
$env:ARKTS_WIKI_ADMIN_USER = "admin"
$env:ARKTS_WIKI_TRUSTED_ORIGINS = "http://127.0.0.1:5173"
$env:ARKTS_WIKI_COOKIE_SECURE = "0"
python -m arkts_wiki.cli.serve --publication-worker --port 8000
```

生产环境必须使用 HTTPS，保持 Secure Cookie 默认值，并把
`ARKTS_WIKI_TRUSTED_ORIGINS` 设为实际前端同源地址。需要处理人工文档发布任务时，
以 `--publication-worker` 启动后台 Worker；正式服务必须不传 `--release`，由 registry 装载活动版本。

AI 助手需要 `DEEPSEEK_API_KEY` 环境变量；配置后在上述命令增加 `--ai`。未配置密钥时省略
`--ai`，检索、阅读和文档管理仍可正常使用。当前 AI 配置允许向 DeepSeek 发送用户问题和检索证据，
且尚未启用自动脱敏，生产部署前应先确认数据外发策略。

Windows 用户若已配置脚本要求的全部用户级环境变量（包括 DeepSeek 密钥），也可以运行：

```powershell
.\scripts\start_local_wiki.ps1
```

前端开发服务器会把 `/v1` 代理到 `http://127.0.0.1:8000`：

```bash
npm install
npx playwright install chromium             # 首次运行 E2E 时执行
npm run generate:api
npm run dev

npm run typecheck
npm test
npm run test:e2e
npm run build
```

生产部署需要让前端与 `/v1` 同源，或在反向代理中提供等价路由；当前后端没有静态文件挂载与 CORS 配置。

导出前端所需的接口契约：

```bash
python -m arkts_wiki.cli.serve --export-openapi schemas/openapi.json
```

## 数据不在仓库里

`data/`（32 GB 只读语料）、`work/`（8.5 GB 知识库与发布资产）、`sync/mirrors/`
（2.4 GB 裸镜像）均不纳入版本控制。新克隆仓库只有代码、配置、规则与基线清单，
不能直接获得当前可搜索的 RuntimeBundle；必须另行提供冻结语料和运行资产，或按照摄取与发布流程重建。
公开中文语料的范围和固定 commit 由 `config/corpus_ingest.json` 与 `config/corpus_profile.json` 定义，
`config/m0_sources.json` 仅保留早期混合来源配置，不再代表活动公开语料范围。

`data/` 是**只读证据区**（MIG-002）：同步、解析、索引与发布均不得向其写入。

## 已知阻塞项

| 事项 | 影响 |
|---|---|
| §11.2 的 AI 质量门槛 | 需隐藏验收集与人工 0—3 分级标注，当前不具备 |
| 语义通道相关性标定 | 实测无可用绝对阈值（见 ARCHITECTURE §8.3），向量仅参与融合排序 |
| 语料范围取舍 | 活动公开投影按决策排除了 4 份 ArkTS PDF；`spec_concept` 机器评测会低于原混合语料基线 |
| 管理权限验收 | 后端已实现 Cookie 会话认证、能力型 RBAC、Origin 校验与 401/403 契约；上线前还需按实际域名配置 HTTPS 和可信 Origin |
| 规则回滚 | OpenAPI 没有回滚写端点；页面只展示发布记录与禁用态说明，不伪造调用 |
| OpenAPI 成功响应类型 | 多数响应仍是通用对象，AI SSE 也未在 OpenAPI 中声明；前端对搜索/AI JSON Schema 生成类型，其余响应防御性解析 |

完整清单见 ARCHITECTURE §10。
