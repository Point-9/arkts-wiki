# 前端交接：给 Codex 5.6 的构建提示词

把下面整段作为初始提示交给 Codex 5.6。它假定仓库已 clone、后端可运行。

---

## 任务

为 ArkTS Wiki 实现 L6 Web 前端，对应 `ARKTS_WIKI_SRS.md` 附录 C 的九个页面。
技术栈已由 DEC-009 冻结：**React + Vite + TypeScript**。

后端已完成，21 个 HTTP 端点的完整契约在 `schemas/openapi.json`。**不要新增后端接口**，
也不要绕过 `/v1/search` 自己查数据库——SEA-002 / SEA-014 规定文档搜索、组件视图与 AI
必须共用同一检索契约。缺接口时先停下来说明，而不是自己造一个。

## 先建验证回路，再写页面

没有断言的前端只是"看起来对的代码"。请按此顺序：

1. **类型不手写**。从 `schemas/openapi.json` 生成 API 类型与客户端
   （`openapi-typescript` + 一层薄 fetch 封装即可）。手写等于给已冻结的契约再造
   一份真相源，它必然漂移。生成命令写进 `package.json` 的 script。
2. **组件测试**（Vitest + Testing Library）。
3. **端到端断言**（Playwright），至少覆盖下面"硬规则"一节的每一条。

## 硬规则：这些错了看不出来，所以必须有断言

这个系统的全部价值在于**如实呈现**。前端最自然的坏习惯恰好会把它毁掉：为了页面好看
而隐藏 null、用默认值填空、把低相关结果混进主列表。逐条加断言：

| 规则 | 断言 | 依据 |
|---|---|---|
| `exploratory[]` 与主结果**物理隔离** | 探索性结果不得出现在主结果容器内，且必须带明确警告 | SEA-009 |
| `degradation_notices[]` 与 `gap_notices[]` 必须显示 | 非空时页面上可见 | SEA-017 / §3.4 |
| `has_more === null` 显示为"未知" | 不得渲染成"没有更多" | 附录 F |
| `upstream_url` 为 null 时显示其状态 | 显示 `missing` / `pending_admin` / `not_applicable`，不得隐藏该字段 | UI-001 / MAN-006 |
| 外部链接不得称为"永久链接" | 文案检查 | UI-001 |
| 过时/废弃/候选/社区/AI 草稿标识不可混淆 | 五种标识视觉上可区分 | UI-002 |
| 过滤器按能力矩阵动态启用 | `GET /v1/capabilities` 中 `enabled=false` 的过滤器必须禁用或隐藏 | SEA-017 / AC-SEA-02 |
| 不得靠隐藏元素绕过权限 | 隐藏按钮不等于服务端拒绝；越权请求仍应收到 4xx | UI-006 / IAM-001 |
| AI 回答默认不保存 | 只有点"保存为建议草稿"才调 `POST /v1/ai/drafts` | AIA-009 |
| AI 来源编号可点击且定位正确 | `content` 里的 `[n]` 对应 `citations[n-1]`，跳转到正确文档与章节 | AIA-018 |
| 总览翻页不得造数 | 类别头部的 `document_count` 与翻完全部页的条数相等 | — |
| 总览只有两层 | 文档节点不得可展开出子层 | 产品要求 |

## 页面清单

附录 C 的九个页面，加上本期新增的总览页。按此顺序做，前四项是核心：

0. **总览页** — `GET /v1/overview` 与 `GET /v1/overview/{category}`。严格两层：大类别 → 具体文档，
   **不得再嵌套第三层**。类别顺序按接口返回的数组顺序渲染，不要在前端重排
1. **文档搜索页** — 查询输入（含 URL 粘贴，走 `POST /v1/resolve`）、返回量 5/10/20
   （**只能是这三个值**，SEA-003）、七个核心过滤器、结果卡片（SEA-006 全字段）、
   去重簇展开、零结果提示、低相关区隔离
2. **文档阅读页** — `GET /v1/documents/{id}`：目录、正文、代码块复制、适用平台/版本、
   来源等级、状态标识、时间四元组、`snapshot_url`、`upstream_url`、翻译版本跳转
3. **AI 助手页** — `POST /v1/ai/ask` 是 **SSE 流**（见下）、来源索引列表、
   `notices[]` 展示、显式"保存为建议草稿"。报告正文是 Markdown，**不要套固定章节模板**（AIA-003）
4. **组件/规范详情页** — `GET /v1/symbols/{id}`：定义与签名、按版本分组、关联跳转
5. 人工文档管理页 — `POST /v1/manual/documents` 及其状态动作
6. 审核队列页 — `GET /v1/admin/review-queue` + review/lifecycle 动作
7. 冻结来源页 — `GET /v1/catalog/sources`（只读；周期同步与远程状态属于 V1，不要做）
8. 规则与发布管理页 — `GET /v1/catalog/{exclusions,dedup-clusters,releases}`
9. 缺口与告警页 — `GET /v1/catalog/{gaps,health}`

## 总览的两个坑

**一、中英文已经折叠了，不要再当两篇。** 10,619 条记录里有 3,996 组互为翻译，
接口已按翻译关系折成 6,623 篇。响应里同时给出 `document_count`（折叠后）、
`record_count`（原始）与 `collapsed_translations`，两个数字差四千多是正常的。
被折叠掉的语言版本在每条的 `translations[]` 里，必须可达（UI-006）。

**二、`language` 只换代表，不换分组。** 传 `?language=en` 得到的是同一批文档的
英文标题，**条数不变**。某组没有请求语言的版本时会回退到已有语言，此时条目的
`language` 会与请求不一致——这是实情，要显示出来，不要强行当作请求语言渲染。

当前实测分布（折叠后）：API 参考 3,809 / 版本说明 1,405 / 概念说明 948 /
开发指南 373 / 入门教程 57 / 常见问题 31。**API 参考一类就有四千篇**，
两层结构下它必须靠翻页与类别内搜索才能用，不要指望一屏列完。

## SSE 事件格式（OpenAPI 描述不了流式响应）

`POST /v1/ai/ask` 返回 `text/event-stream`，三种事件：

```
event: delta
data: {"text": "正文增量"}

event: response
data: { 完整的 ai-response-contract-1.0.0 体，含 citations/notices/diagnostics }

event: error
data: { ai-error-contract-1.0.0 体 }
```

要点：
- **正文边流边显示，但来源索引要等 `response` 事件**。编号到事实的映射要等模型引用
  完才能确定，中途给出的列表会包含尚未被引用的条目。
- `error` 事件可能出现在流已经开始之后（HTTP 状态码此时已发出）。必须按错误渲染，
  **不能当作正文继续拼接**。
- 请求体与两个契约的 JSON Schema 在 `schemas/ai_response-1.0.0.schema.json` 与
  `schemas/ai_error-1.0.0.schema.json`。

## 环境

```bash
pip install -e ".[dev,http,semantic]"
$env:DEEPSEEK_API_KEY = "..."      # AI 页需要；不设则 AI 路由返回 401，检索不受影响
python -m arkts_wiki.cli.serve --ai --port 8000
```

需要本地 `work/knowledge.db` 与发布资产。若没有，先按 README 的"运行"一节构建；
构建约需数小时（语料解析）+ 196.8 秒（发布）。

**没有后端也能起步**：`schemas/openapi.json` 足以生成类型与 mock。可先用契约级 mock
把九个页面搭起来，再接真后端。

## 浏览器范围

最近两个大版本的 Chromium 内核桌面浏览器。移动端与旧版浏览器不计入 MVP 缺陷（UI-007）。

## 需要知道的语料现状

这些不是 bug，是当前语料的真实状态，页面必须如实呈现而不是掩盖：

- `upstream_url` **全部为 NULL**（MAN-006 未补录），`upstream_url_status` 为
  `missing` 或 `pending_admin`。外部链接区域要显示状态而不是留空。
- `license_status` 与 `review_status` 全为 NULL，即"尚未审批"，不是"已批准"。
- 发布闸门当前拦下全部内容，没有已激活发布。检索通过显式 `--release` 回放。
- `search_facets.sdk_version` 恒为 NULL，`sdk_version` 与 `published_at` 两个条件
  过滤器在能力声明里是 `enabled=false`，UI 必须禁用它们。

## 不要做的事

- 不要新增或修改后端接口；不要绕过 `/v1/search`
- 不要手写 API 类型
- 不要给 `content` 套固定章节模板
- 不要把 `exploratory[]` 混进主结果
- 不要为了页面整洁而隐藏 null 字段——空值本身是信息
- 不要实现 V1 范围（远程同步、周期任务、Webhook、镜像修复）

## 完成判据

- 附录 C 九个页面的最小交互齐备（UI-006）
- 上面"硬规则"每一条都有通过的端到端断言
- `npm run typecheck` 与测试全绿
- 类型由 `schemas/openapi.json` 生成，仓库内无手写 API 类型

---

## 交接清单（人工确认）

- [x] `.gitignore` 已排除 `data/`、`work/`、`sync/mirrors/`，实际入库 176 文件 / 9 MB
- [x] 已扫描：无密钥字面量进入版本控制
- [x] `schemas/openapi.json` 已导出（21 端点），并有测试防止过期
- [x] `README.md` 说明现状、运行方式与已知阻塞项
- [x] 推送到 https://github.com/Point-9/arkts-wiki
- [x] 在 GitHub 仓库设置里确认 `DEEPSEEK_API_KEY` 不出现在任何 Actions 配置中
