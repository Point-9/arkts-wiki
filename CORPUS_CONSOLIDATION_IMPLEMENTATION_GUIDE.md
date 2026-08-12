# 中文主语料精简与 Managed RuntimeBundle 切换实施准则

> 状态：已实施并激活
>
> 基线日期：2026-08-11
>
> 适用仓库：`D:\Wiki`
>
> 目标：把固定 OpenHarmony `docs` commit 的 `zh-cn/**` 设为唯一公开 Git/PDF 文档主语料，同时保留已发布人工文档、完整 API 符号索引、认证/RBAC、发布流程和可回滚的旧 RuntimeBundle。

---

## 1. 决策与完成定义

本次“只保留 `zh-cn`”只改变**在线 RuntimeBundle 的公开文档投影**，不删除控制库、只读证据区、Git 镜像、PDF 原件、向量缓存或历史 Release。

主语料唯一允许规则为：

- `repo_path = official/openharmony_gitcode/docs`
- `source_commit = 189e0f2ddb93682c9e9d3e493007d35e35d105dd`
- POSIX 规范化后的 `file_path` 以 `zh-cn/` 开头

此外仅允许已经通过正式发布闭环、当前位于活动 RuntimeBundle 中的 `manual/**` 人工文档继续作为补充层。`symbols` 是独立的结构化 API 能力，不属于经典文档目录，必须完整保留。

只有同时满足以下条件才算完成：

1. 候选文档只包含上述主语料与活动人工文档。
2. 候选保留父 Release 的全部符号及符号 FTS 成员。
3. 候选关键词、facet、向量和能力声明来自同一个 Release。
4. 保留切片的向量从内容寻址缓存复用；被排除切片不再出现在 `vector_ids.json`。
5. 全部后端、前端、OpenAPI、E2E 和运行时冒烟测试通过。
6. 候选通过四项发布门禁后才切换；任一步失败都保持旧 Release 在线。
7. 激活后旧 Release 仍可用作精确回滚点。

## 2. 当前不可变基线

实施前事实：

| 项目 | 基线 |
|---|---:|
| 控制库冻结文档 | 10,619 |
| 控制库冻结切片 | 164,631 |
| 符号 | 26,259 |
| 当前活动 Release | `rel-416d827adc068932` |
| 活动人工文档切片 | 3 |
| 活动 Release 总切片/向量 | 164,634 |
| 目标 `zh-cn` 文档 | 5,694 |
| 目标 `zh-cn` 切片 | 74,321 |
| 目标候选总切片/向量 | 约 74,324（以激活时活动人工文档为准） |

预期从公开文档投影排除 4,925 篇冻结文档和 90,310 个冻结切片，主要包括英文镜像、候选 ArkUI 架构资料、引擎/样例文档和 4 份 ArkTS PDF。该差异是本次唯一允许的大规模知识成员变化。

控制库 `work/knowledge.db` 中的冻结事实、人工文档控制面、认证会话、发布任务和审计记录不得因本次投影而被删除或改写。

## 3. 不可破坏的不变式

1. **候选隔离**：只在 `work/releases/.building/` 中复制并修改候选数据库，禁止就地修改活动 Release。
2. **显式父版本**：候选必须绑定构建开始时唯一活动的 `rel-416d827adc068932`；构建期间活动指针变化则拒绝激活。
3. **控制面隔离**：认证、AI 会话、审核历史、publication job 和完整审计只存在控制库，不进入公开 RuntimeBundle。
4. **人工文档保留**：已发布人工 revision、稳定 document/chunk ID、生命周期和公开阅读能力保持不变；草稿和审核中文档不得泄露。
5. **符号不变**：`symbols` 与 `symbols_fts` 的 ID 集合必须和父 Release 完全一致。
6. **文档删除不连带符号**：删除非目标文档时只清理其 document/section/chunk/文档关系和去重派生，不得按同路径删除符号或符号 FTS。
7. **向量严格对齐**：`vector_ids.json` 必须与候选 `chunks` 一一对应，矩阵行数、维度、有限值与 L2 归一化全部通过。
8. **缓存而非重算**：向量缓存按嵌入档案和内容哈希复用；本次目标为保留切片全部复用。任何重新计算必须在报告中列出原因和数量。
9. **单一运行时**：Search、Library、AI、capabilities、链接解析和文档阅读必须租用同一个 RuntimeBundle。
10. **失败保持旧版**：复制、投影、对账、索引、向量、验证、登记或激活任一步失败，旧 Release 不变。
11. **原始证据不动**：禁止写入 `data/` 与 `sync/mirrors/`，禁止删除 PDF 原件和历史 Release。
12. **接口稳定**：本次不新增 HTTP 路由，不改变 OpenAPI、请求/响应字段、认证/RBAC 或前端路由。

## 4. 版本化语料投影配置

新增 `config/corpus_profile.json` 并纳入 `ConfigBundle` 和 `rules_fingerprint`。配置采用默认拒绝：只有明确允许的主语料与人工命名空间可以作为文档保留。

配置必须声明：

- profile 版本；
- 固定仓库路径、40 位 commit 和 `zh-cn/` 路径前缀；
- `manual/` 补充层；
- `preserve_symbols=true`；
- `release-notes` 保留策略。

本轮保留 `zh-cn/release-notes/**`，因为它属于用户指定目录。为保证既有检索质量基线不被无评测地改变，本轮不新增 AI 专用过滤或重排规则；若后续需要给版本说明降权，应先建立人工相关性评测集并提升 retrieval profile 版本。

## 5. 新增离线运维流程

现有 `bootstrap-managed` 只允许从 legacy 基线创建第一个 managed RuntimeBundle，不能处理已经 managed 的父版本。新增专用命令：

```powershell
python -m arkts_wiki.cli.release `
  --db work/knowledge.db `
  --work work `
  project-corpus `
  --parent-release rel-416d827adc068932 `
  --actor admin
```

默认只执行：

1. 取得 `publish:index` 排他锁；
2. 验证父 Release 唯一活动、完整、门禁通过且没有运行中的 publication job；
3. 用 SQLite backup API 复制父 Release 的 `knowledge.db` 到 `.building`；
4. 执行既有公开投影清理；
5. 按 `corpus_profile.json` 删除非目标文档，但保留全部符号；
6. 全库重算翻译/去重派生并物理 `VACUUM`；
7. 构建关键词、facet 和完整向量资产；
8. 运行现有 RuntimeBundle 完整性与发布门禁；
9. 把不可变候选提升到 `work/releases/<release_id>`，但不切换活动指针；
10. 输出投影前后计数、向量复用统计、manifest 和回滚父版本。

人工确认后，以相同命令增加 `--activate`。激活必须再次验证活动父版本未变化，并在一个控制库事务中更新 registry 与写入审计。服务进程必须停止或由具备 RuntimeRouter 原子交换能力的进程执行；本次采用“先验证候选、停服务、显式激活、registry 驱动重启”。

## 6. 候选投影与清理规则

删除非目标文档时必须清理：

- 对应 `chunks_fts`、`chunks`、`sections`、`document_revisions`；
- 以 document ID 或 chunk ID 为端点的 relations；
- `dedup_members`、`dedup_not_merged`、无成员的 dedup cluster；
- 对应 tombstone 文档事实。

不得清理：

- `symbols`、`symbols_fts`；
- 仍被符号使用的文件自然键关系；
- `repositories`、`source_snapshots`、`file_revisions` 等来源证据；
- 合法活动人工文档；
- 控制库中的 publication/auth/audit 数据。

投影后必须重新执行 `reconcile_store()`，确保只剩单语种时翻译关系和去重主文档不再引用已排除文档。

## 7. 向量策略

本次不是重新摄取，也不是重新训练或全量重新嵌入。流程会生成新的完整候选向量资产：

- 父 Release 和全局 `VectorCache` 只读作为复用来源；
- 保留切片按 embedding profile + 规范化输入哈希命中缓存；
- 新 `vectors.npy` 只按候选 chunk ID 顺序组装；
- 被排除的约 90,310 个切片不进入候选 ID 列表；
- 当前人工文档的 3 个向量继续复用；
- 父 Release 的向量文件不被修改。

门禁目标为 `vectors_embedded=0`、`vectors_reused=候选切片数`。若不为零，候选仍不得直接激活，必须先说明缓存未命中的具体输入。

## 8. 验收矩阵

### 8.1 数据与发布

- 控制库 knowledge digest 在候选构建前后不变。
- 候选非人工文档精确为 5,694，切片精确为 74,321。
- 候选人工文档/revision/chunk 与父 Release 一致。
- 候选 symbols 与父 Release 均为 26,259，ID 集合一致。
- 候选无 `en/**`、PDF、候选规范、引擎或样例文档。
- manifest 的 `validation_passed/build_ok/quality_ok/publishable` 全为 true。
- 候选向量数与候选 chunks 数一致，`embedded=0`。
- registry 在激活前仍指向父 Release，激活后恰有一个 active。

### 8.2 行为回归

- 公开总览、经典目录、搜索、文档阅读和来源健康页可用。
- `zh-cn` 文档的相对链接继续精确跳内部页面；指向已排除目标时只回退到可信固定 commit 上游，不错误映射、不使用 `href="#"`。
- API symbol 搜索的固定查询和 ID 不变。
- 人工文档仍可被 keyword/vector/hybrid、阅读页和 AI 引用。
- 未登录写操作为 401；无 capability 或不可信 Origin 为 403。
- upload → review → publication job → active 以及 withdraw/restore/retry 不退化。
- AI、Search、Library 与 capabilities 返回同一新 Release ID。

### 8.3 自动化命令

```powershell
python -m pytest tests/unit
python -m compileall -q src
python -m ruff check src tests
python -m arkts_wiki.cli.serve --export-openapi schemas/openapi.json
npm run generate:api
npm run typecheck
npm test
npm run build
npx playwright test web/e2e/hard-rules.spec.ts --workers=1
git diff --check
```

## 9. 激活与回滚

激活前记录：父 Release、候选 Release、两份 manifest 摘要、控制库 digest、计数、固定查询和人工文档 ID。

激活顺序：

1. 停止后端及 publication Worker；
2. 确认没有 running/queued publication job；
3. 使用带 `--activate` 的同一投影命令执行 compare-and-swap 激活；
4. 不传 `--release`，按 registry 重启后端与 Worker；
5. 验证 `/v1/capabilities`、总览、搜索、文档、AI、登录和人工文档；
6. 保留父 Release，不做清理。

若出现异常：

```powershell
python -m arkts_wiki.cli.release --db work/knowledge.db --work work rollback
```

回滚后必须 registry 驱动重启并重跑上述冒烟。不得在仍加载新 RuntimeBundle 的进程中只修改 registry 指针。

## 10. 实施记录

| 阶段 | 状态 | 证据 |
|---|---|---|
| A 基线与范围冻结 | 已完成 | 本文第 2 节；活动父版本 `rel-416d827adc068932` |
| B 版本化 profile 与投影代码 | 已完成 | `config/corpus_profile.json`、`service/corpus.py`、`PublicationService.project_corpus_managed()`、`release project-corpus` |
| C 候选构建 | 已完成 | 候选 `rel-71dc0f62166230a7`；四项门禁全部通过；74,324 个向量全部复用、重新嵌入 0 个 |
| D 全量回归 | 已完成 | 后端单元测试 829 通过；前端 24 个组件测试通过；E2E 24 通过、1 按设计跳过；类型检查、构建、compileall、目标 Ruff、`git diff --check` 通过 |
| E 激活与运行时冒烟 | 已完成 | 2026-08-11 19:36:52 +08:00 激活；正式端口返回新 Release；搜索、阅读、内部链接、符号、AI、认证均通过 |

### 10.1 实际投影结果

| 项目 | 父 Release | 新活动 Release | 变化 |
|---|---:|---:|---:|
| 文档 | 10,620 | 5,695 | -4,925 |
| 切片 | 164,634 | 74,324 | -90,310 |
| 已发布人工文档 | 1 | 1 | 0 |
| 符号 | 26,259 | 26,259 | 0 |
| 向量 | 164,634 | 74,324 | 按新候选完整重组 |

新活动 Release 的组成精确为 5,694 篇固定 commit 下的 `zh-cn/**` 文档和 1 篇已发布人工文档；对应切片分别为 74,321 和 3。投影没有删除控制库、原始证据、向量缓存或任何历史 Release。

关键标识：

- 语料 profile：`corpus-profile-1.0.0`
- 投影操作：`projection-61ac14d21951bc34abbdbbd9`
- 新活动 Release：`rel-71dc0f62166230a7`
- 精确回滚点：`rel-416d827adc068932`
- 新知识摘要：`0cf87959e718d12deb1845edda1c01a6a279da684af4784c47a65cd53567d505`
- 新索引输入摘要：`2d33bd851651aecc2b0c16260d45af4980046fded2cbc6e610675df0e407fe08`

### 10.2 向量与发布门禁

新候选仍生成一套完整的 `vector_ids.json` 和 `vectors.npy`，但它不是重新训练，也没有重新调用嵌入模型。74,324 个候选切片全部从内容寻址向量缓存复用，`vectors_embedded=0`、`vectors_reused=74324`，向量维度保持 512。被排除切片的旧向量只存在于父 Release 和缓存中，不会进入新活动 RuntimeBundle。

新 manifest 的 `validation_passed`、`build_ok`、`quality_ok`、`publishable` 均为 `true`；父、新候选数据库的 `PRAGMA quick_check` 均为 `ok`。激活采用活动父版本 compare-and-swap，并写入 `release.corpus_projection_activated` 审计事件；当前没有运行中的 publication job。

### 10.3 行为回归结果

- `/v1/capabilities`、总览、搜索和 AI 均报告 `rel-71dc0f62166230a7`。
- 公开总览为 5,695 篇；旧英文 ArkUI 文档返回 404，中文 ArkUI、人工文档正常返回 200。
- ArkUI 目录中的内部链接可跳转到另一篇 Wiki 文档；未收录目标回退到固定 commit 的可信上游链接。
- 人工文档唯一标记 `ZK-WIKI-20260811` 可被关键词检索和 AI 检索引用。
- 固定符号查询仍返回相同 symbol ID 集合。
- 未登录人工文档写操作返回 401 `authentication_required`。
- 浏览器硬规则结果为 24 passed、1 skipped；跳过项是仅在显式 real-backend E2E 环境启用的重复未授权写检查，本次已另以正式端口直接验证 401。

40 条机器标注检索集在新语料上的总体结果为 Hit@1 0.8824、Hit@3 0.9118、Hit@5 0.9412、MRR 0.9029、来源可追溯率 1.0。下降集中在 `spec_concept`，原因是用户明确要求排除原有 4 份 ArkTS PDF 规范；主场景 `scenario_m0` 的 Hit@1/3/5 和 MRR 仍均为 1.0。这是语料范围收窄的已知取舍，不是运行时或索引故障。

### 10.4 运行状态与解释

正式后端已按 registry 重启并加载新活动 Release。`/v1/catalog/health` 仍显示控制库中的 10,619 篇冻结证据，这是有意保留的治理/追溯事实；它不等于当前公开总览，当前公开投影应以 `/v1/overview` 的 5,695 篇为准。

如需回滚，先停止后端与 Worker，再执行第 9 节的 `rollback` 命令并按 registry 重启。旧 Release 未被删除。
