# 固定 Commit 全量中文语料补摄取实施准则

> 状态：已完成并激活
>
> 日期：2026-08-11
>
> 仓库：`D:\Wiki`

## 1. 目标与纠正事项

将 OpenHarmony `docs` 仓库固定 commit
`189e0f2ddb93682c9e9d3e493007d35e35d105dd` 下 `zh-cn/**` 中的全部可解析文档加入 Wiki。

上一轮 `project-corpus` 只对原 M0 数据库做公开投影，能够删除范围外内容，却不能补入原 M0 白名单从未摄取的目录。本轮新增“候选内全量补摄取”步骤，纠正这个缺口。

固定 commit 的确定性盘点结果：

| 项目 | 数量 |
|---|---:|
| Git 树文件 | 32,350 |
| `zh-cn/**` 可解析 Markdown（`.md` / `.markdown`） | 9,247 |
| 超过 8 MiB 上限 | 0 |
| 当前活动 Release 中该来源中文文档 | 5,694 |
| 待补文档 | 3,553 |

图片、媒体、字体、归档等二进制资源继续作为上游证据与链接目标，不作为独立 Wiki 文档渲染。该口径符合现有前端“不渲染文档图片”的规则。

## 2. 不可破坏的不变式

1. 不修改活动 Release 的任何文件。
2. 不在 `work/knowledge.db` 控制库中摄取正文；认证、RBAC、人工草稿、任务和审计保持隔离。
3. 从当前唯一活动 managed Release 用 SQLite backup 创建 `.building` 候选。
4. 只在候选库中运行固定来源、固定 commit、固定路径范围的全量 upsert。
5. 原 M0 配置和历史排除审计保持不变；本次固定主语料不应用历史 document exclusions，避免 1,941 篇中文文档再次被排除。
6. 已发布人工文档及其稳定 document/revision/chunk ID 保持不变。
7. 既有 26,259 个 API symbols 及 symbols FTS 保持不变；本次只摄取文档类别，不重新摄取声明或源代码。
8. 摄取后再次执行 `corpus_profile.json` 默认拒绝投影，只允许固定仓库、固定 commit、`zh-cn/` 与已发布人工文档。
9. 每个被纳入的 Markdown 文件必须恰好对应一个数据库文档；失败、deferred、unrouted 或路径集合差异均阻断发布。
10. 关键词、facet、完整向量、能力声明和知识库必须来自同一个新 Release。
11. 保留切片向量按内容寻址缓存复用；只为新增或内容输入变化的切片计算向量。
12. 四项门禁全部通过后才允许 compare-and-swap 激活；失败时旧 Release 继续在线。

## 3. 版本化配置

新增 `config/corpus_ingest.json`，声明：

- `corpus-ingest-1.0.0` profile；
- 唯一来源 `official/openharmony_gitcode/docs`；
- 固定 40 位 commit；
- 可信远端 `https://gitcode.com/openharmony/docs.git`；
- 文档范围 `zh-cn/**/*.md`、`zh-cn/**/*.markdown`；
- 不应用历史 document exclusions；
- 预期文档数 9,247；
- 精确路径清单 SHA-256：
  `30029e98e3eb33393291143be0f026f237fdaeb4b80396c696ef11080f08e52a`。

该配置必须登记进 `ConfigBundle` 与 `rules_fingerprint`，以保证范围变化必然产生新的索引输入摘要和 Release。

## 4. 候选刷新流程

新增离线命令：

```powershell
python -m arkts_wiki.cli.release `
  --db work/knowledge.db `
  --work work `
  refresh-corpus `
  --parent-release <当前活动 Release> `
  --actor admin
```

执行顺序：

1. 验证父 Release 唯一活动、managed、门禁完整且摘要一致。
2. 取得 `publish:index` 排他锁。
3. SQLite backup 父 `knowledge.db` 到隔离候选。
4. 清理控制面表，仅保留公开 RuntimeBundle 表。
5. 在候选专属 ingest work 目录物化并解析 9,247 篇文档。
6. 先清除候选中该主语料旧文档的搜索派生物，再全量写入文档、revision、section、chunk、FTS 与来源证据并执行全库 reconcile，保证旧切片不会残留。
7. 严格比较“镜像纳入路径、解析路径、数据库路径”三个集合。
8. 应用最终 `corpus_profile` 投影，保留已发布人工文档和全部既有 symbols。
9. 构建完整关键词、facet、向量和 capabilities 资产。
10. 验证数据库、资产摘要、向量行数、嵌入档案及四项发布门禁。
11. 默认只提升不可变候选，不改 registry。
12. 冒烟通过且服务停止后，以相同命令加 `--activate` 原子切换。

## 5. 验收条件

- 主来源、固定 commit、`zh-cn/` 文档路径集合与镜像的 9,247 个 Markdown 路径完全相等。
- 用户指出的 `zh-cn/application-dev/web/app-takeovers-web-media.md` 存在、可检索、可阅读。
- 候选无英文、旧 PDF 规范、样例仓库、引擎仓库或候选规范文档。
- 已发布人工文档仍可检索、阅读和被 AI 引用。
- symbols 数量与父 Release 相等，固定 symbol ID 集合不变。
- `chunks_fts` 与 chunks 一致；向量 ID 集合与 chunks 一致。
- manifest 的 `validation_passed/build_ok/quality_ok/publishable` 全部为 true。
- build-only 不改变活动 Release；激活审计记录父、新 Release 和刷新报告。
- 总览、关键词、向量、文档链接、AI、登录、上传/发布流程及前端硬规则回归通过。

## 6. 回滚

激活前保留当前活动 Release。异常时先停止后端和 Worker，再执行：

```powershell
python -m arkts_wiki.cli.release --db work/knowledge.db --work work rollback
```

回滚后按 registry 重启服务。禁止只修改 registry 而让进程继续持有新 RuntimeBundle。

## 7. 实施记录

| 阶段 | 状态 | 证据 |
|---|---|---|
| 范围盘点 | 已完成 | 9,247 个目标 Markdown；3,553 个当前缺口；0 deferred |
| 版本化配置与代码 | 已完成 | `corpus-ingest-1.0.0`；`refresh-corpus`；严格路径/来源/重复构建门禁 |
| 自动化测试 | 已完成 | 后端单元 839 项通过；刷新/投影定向 66 项通过；前端组件 24 项、E2E 24 项（1 项按环境跳过）、typecheck、build 通过；完整慢测仅发现 2 条已过期来源缺口基线，修正后定向重跑 2/2 通过 |
| 候选构建与向量 | 已完成 | `rel-a20e92d9ba1bc9c2`；首次构建约 27 分钟；103,840 个完整向量，28,480 个新嵌入输入、74,327 个缓存复用输入；维度 512 |
| 激活与运行时回归 | 已完成 | 2026-08-11 21:39（UTC+8）完成 CAS 激活；正式后端、前端、总览、检索、阅读、站内链接、AI 与认证/RBAC 冒烟通过 |

### 7.1 最终活动版本

| 项目 | 结果 |
|---|---|
| 父 Release / 回滚点 | `rel-71dc0f62166230a7` |
| 新活动 Release | `rel-a20e92d9ba1bc9c2` |
| 发布操作 | `projection-92557a7493cb2330cacfd1c1` |
| Knowledge digest | `27d33d822be5fcc531e01c3e36e9d848c3cfbe05e6e88977645de989bf6b882f` |
| Index input digest | `3e082cbe77d55cfc3e5fea21276f447456ca79e48b65d99f618734e2438041fc` |
| 发布门禁 | `validation_passed/build_ok/quality_ok/publishable = true` |
| SQLite / 资产校验 | `integrity_check = ok`；5 个发布资产 SHA-256 全部匹配 |

最终 RuntimeBundle 精确包含：

- 9,247 篇固定 commit 的 `zh-cn/**` Markdown；
- 1 篇已发布人工文档；
- 92,866 个章节、103,840 个切片及同量向量；
- 26,259 个既有 API symbols；
- 0 个摄取失败、0 deferred、0 unrouted、0 来源缺失；
- 路径集合 SHA-256 为 `30029e98e3eb33393291143be0f026f237fdaeb4b80396c696ef11080f08e52a`。

构建仅在候选中替换原有 5,694 篇主语料文档，并清理其 74,321 个旧切片和 62,928 个旧章节；控制库、认证/RBAC、人工文档、symbols、历史 Release 与回滚点均未被原地修改。激活重跑复用了全部 103,840 个向量，未再次调用嵌入模型。

### 7.2 用户指出文档与页面验收

`zh-cn/application-dev/web/app-takeovers-web-media.md` 已映射为文档
`f95e52626a374ae6b412b6de`（《托管网页中的媒体播放》），包含 13 个章节、20 个正文切片：

- 精确标题检索排名第 1，搜索与文档读取均报告新活动 Release；
- 来源 URL、固定 commit、commit 时间、抓取时间与文件路径完整；
- 页面中的文档相对链接会解析到对应 `/documents/<id>`，实测 `enableNativeMediaPlayer` 跳转到另一篇 Wiki 文档及对应锚点；
- HTML 元数据注释不显示，文档图片按既有前端规则不渲染；无法映射的图片目标只保留上游降级信息，不伪造当前页链接。

正式 `/v1/overview` 返回 9,248 篇、6 个一级类别；关键词、symbol、vector 三个检索通道均可用。匿名会话访问受保护治理接口时继续返回 401/403，已发布人工文档仍可读取，人工发布任务队列无等待或运行中的任务。

### 7.3 检索与 AI 回归

在同一套 40 条机器标注集上，新活动语料的 Hit@1 / Hit@3 / Hit@5 为
`0.7941 / 0.9118 / 0.9412`，MRR 为 `0.8539`，正确无结果率与来源可追溯率均为 `1.0`。
与父 Release 相比 Hit@3、Hit@5、零结果和可追溯性不变，只有 3 条查询从第 1 位降至第 2—3 位。
AI SSE 候选冒烟约 8 秒、正式端口复核约 13.5 秒，均正常收到最终 `response` 且无 `error`；流程执行 3 次 Wiki 检索并引用了上述目标文档，回答中正确保留“单个 Web 组件建议不超过 6 个本地播放器”的约束。

内置评测 CLI 在 managed RuntimeBundle 上仍会读取不存在的控制面 `source_gaps` 表；本次通过相同 `SearchService` 运行评测完成发布质量核验。该 CLI 兼容性问题不影响线上搜索、文档、AI、认证或发布流程，未在本次语料范围变更中扩张修改。
