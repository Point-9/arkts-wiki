# ArkTS Wiki：下一位 Opus 接手与收口文档

更新时间：2026-08-07（Asia/Shanghai）

项目根目录：D:\Wiki

新远端仓库：https://github.com/Point-9/arkts-wiki

仓库可见性：Private

规范项目名：arkts-wiki

## 0. 接手后的第一条执行指令

> 本项目采用向前收口，不再恢复或逐行对齐旧 scripts、tools/decl-parser、
> work_legacy、work_new。当前 Git 提交是唯一代码基线，D:\Wiki\work 是唯一规范
> 生成物目录。第一版暂停继续开发 P3 Git 更新能力，保留现有本地增量核心但不扩展
> clone/fetch、定时任务、Webhook 或远程状态管理。接手后优先修复统一发布门禁，
> 再完成 P4 的人工文档上传、审核发布闭环和可交付 API，并拆分快速测试与正式验收。

以上两项是项目负责人已经确认的范围决策，不得在没有新决策的情况下重新开启旧资产
恢复审计或 P3 远程同步开发。不得直接修改数据库或把人工文档复制进 work 绕过管线。

## 1. 一句话结论

这不是一个应当推倒重写的项目。按当前快照的粗略审计：

- 75%–85% 是可继续使用的核心底座。
- 10%–15% 是一次性迁移与等价验证，虽不直接形成产品功能，但具有审计价值。
- 明确走弯路或无用的约 5%–10%。
- 约 20%–30% 的现有实现仍需补全或返工；这部分与前述比例重叠，不等于废代码。

当前最重要的工作不是继续扩功能，而是把“代码存在”“原型可跑”和“达到 SRS
发布标准”三种状态重新分开。

## 2. 当前快照规模与数据边界

### 2.1 代码规模

按 2026-08-06 当前文件逐行统计：

| 分组 | 文件数 | 行数 |
| --- | ---: | ---: |
| 生产 Python（src/arkts_wiki） | 52 | 9,813 |
| ArkTS 解析服务 MJS（排除 node_modules） | 5 | 768 |
| 测试 Python（tests） | 23 | 5,456 |

这些数字会随接手后的修改变化，只用于判断项目量级。

### 2.2 本地数据与生成物

| 路径 | 当前状态 | 约束 |
| --- | --- | --- |
| D:\Wiki\data | 517,542 个文件，59,339,218,961 bytes | 只读证据区；绝不提交 Git |
| D:\Wiki\work | 23,460 个文件，4,087,139,070 bytes | 当前唯一生成物工作区；绝不提交 Git |
| D:\Wiki\work\knowledge.db | 2,322,747,392 bytes | 当前正式数据库候选；未确认前不得删除或重建覆盖 |
| D:\Wiki\sync\mirrors | 2,527,157,936 bytes | 上游裸镜像；绝不提交 Git |
| D:\Wiki\sync\rules | 3 个文件，3,305,207 bytes | 规则与迁移证据，应提交 Git |
| D:\Wiki\baseline | 9 个清单文件，约 4.6 MB | 基线证据，应提交 Git |
| D:\Wiki\tools\arkts-parser | 存在 | 源码与 lockfile 提交；node_modules 不提交 |
| D:\Wiki\work_new | 不存在 | 旧实验目录已退役；不再追查迁移过程 |
| D:\Wiki\work_legacy | 不存在 | 旧派生产物已退役；不恢复、不作为验收基准 |
| D:\Wiki\scripts | 不存在 | 旧脚本已退役；不恢复、不逐行对齐 |
| D:\Wiki\tools\decl-parser | 不存在 | 旧解析器已退役；当前 arkts-parser 为唯一实现基线 |

根目录 .gitignore 已明确排除 data、work、sync/mirrors、数据库、缓存、凭据和依赖目录。
不要为了“让 Git 状态干净”去移动或删除被忽略的数据。

## 3. 当前真实阶段状态

| 阶段 | 当前判断 | 说明 |
| --- | --- | --- |
| P0 地基 | 基本可用 | schema、identity、错误、日志、指标、锁、安全和测试骨架已经存在。 |
| P1 摄取重构 | 基本可用 | ParserRegistry、常驻 Node 解析服务、缓存和多类解析器已经存在。 |
| P2 知识层与存储 | 核心可用，但发布门禁不完整 | SQLite 知识层、tombstone、关系和完整性检查已存在；元数据缺失尚未阻止发布。 |
| P3 增量链路 | 本地增量核心完成并封存 | ChangeSet、增量摄取、锁、本地幂等和 SyncOrchestrator 已存在。第一版不继续开发远程同步、定时任务或 Webhook；现有代码保留，不删除、不扩展。 |
| P4 服务层 | 进行中，核心库雏形可用但无可交付 API | SearchService、AdminService 与 SQLite keyword/symbol 基础已存在；四入口一致性验收未闭环，无 FastAPI，人工文档全生命周期与 URL 精确反查未实现。 |
| P5 索引后端 | 未开始 | 无 OpenSearch 与语义检索。 |
| P6 应用层 | 未开始 | 无 Web UI 与完整 AI 助手。 |

ARCHITECTURE.md 第 10 节的 P3 定义只覆盖本地增量核心。第一版产品决策是不再扩展该阶段；
应将其标为“本地增量核心完成并封存，远程自动更新不在第一版范围”，而不是继续补齐
完整远程同步。

## 4. 已确认的实现事实

### 4.1 AdminService 已在旧审计之后补上

旧审计曾称 AdminService 不存在；当前快照已经变化：

- src/arkts_wiki/service/admin.py 已实现授权决策和撤销、有效策略、授权投影、
  审核状态、source gap 与审计轨迹。
- src/arkts_wiki/service/__init__.py 已导出相应契约。
- tests/unit/test_service_governance.py 覆盖该服务的主要治理行为。

这解决了“完全没有 AdminService”的旧结论，但不等于 P4 完成：
它是服务类，不是 FastAPI 管理接口，也没有补齐人工文档完整生命周期。

另有一项架构偏差需要登记：ARCHITECTURE.md 第 2.1 节禁止 L5 直接拼 SQL，
但 AdminService 当前在多处直接把 SQL 传给 KnowledgeStore.fetch。接手者应选择
“增加明确的仓储方法”或“修订架构契约”，不要让文档与实现长期互相矛盾。

### 4.2 P3 第一版封存决策

- src/arkts_wiki/sync/gitmirror.py、changeset.py、orchestrator.py 与增量摄取测试继续保留。
- 第一版不实现 git clone/fetch、镜像修复、定时调度、Webhook 或来源状态后台。
- 初始 Git 语料视为冻结基线，后续内容维护以 SRS 已定义的人工文档上传、修订和审核为主。
- 不得为了简化维护而直接修改 SQLite 或向 work 复制派生产物。
- P3 现有测试仍应保持可运行，但不再把远程同步验收列为当前迭代阻塞项。

因此 P3 的准确状态是：

> 本地 Git 增量核心已完成并封存；远程自动更新明确延期，不属于第一版范围。

### 4.3 当前 knowledge.db 是技术验证库，不是可发布库

当前生成报告 D:\Wiki\work\ingest_report.json 显示：

- documents = 10,619
- metadata_issues = 10,615
- 样本问题均为缺少 upstream_url
- collisions = 0
- integrity 各孤儿项为 0
- ok = true

根因在当前源码中仍然存在：

- src/arkts_wiki/knowledge/assembler.py 会记录 metadata_issues。
- src/arkts_wiki/ingest/pipeline.py 的 PipelineResult.ok 只检查碰撞和结构完整性。
- src/arkts_wiki/knowledge/store.py 的 integrity_report 不检查条件必填元数据。
- 写库后的 PipelineResult.ok 还会忽略单项 failures 与 deferred。
- CLI 对单项失败和待处理仍可能返回退出码 0。
- 当前全量管线以空参数创建 DeltaAssembler，没有传入 remote 映射；因此其已有的
  upstream URL 构造函数在这条路径上拿不到所需信息。
- 当前 is_traceable 只要求内部 snapshot_url 与 locator，不能证明外部链接完整。
- config/governance.json 当前关闭 license/review 发布闸门；SearchService 只消费了部分授权过滤，
  没有形成统一审核发布门禁。
- DeltaWriter 会先提交写入，随后才执行全局 reconcile 与完整性检查；后续失败时并不等价于
  “当前发布版本保持不变”。

这不满足 SRS 的外部/Git 来源 upstream_url 必填、人工文档授权审核以及已发布知识元数据
完整率 100% 要求。P3 封存不会消除该问题；Git 初始语料和未来人工文档必须共用同一发布
门禁。在修复前，“知识库校验通过”只能解释为技术构建成功，不能解释为“可发布”。

### 4.4 P4 已有服务层核心雏形，但尚未形成可交付服务

当前值得保留的部分：

- document/scenario/reference/ai 四个方法共用 SearchResponse/SearchHit 契约形状。
- SQLite FTS 与符号通道已经封装成后端接口。
- 语言、权威等级、文档类型、生命周期、语料口径和授权过滤已有基础结构。
- 场景搜索能返回缺失证据类型。

尚未达到 SRS 的部分：

- 粘贴原文 URL 的规范化与 Top 1 精确反查未实现。
- 中文词项长度小于 3 会被 analysis.py 直接丢弃，双字词因此存在已知召回缺口。
- 必要工程配置证据尚不能稳定作为可搜索文档召回。
- 场景搜索与普通文档搜索仍高度同质。
- 平台、API Level、SDK、版本和发布时间过滤尚未实现。
- 当前 AC-SEA-11 风格的契约测试没有实际调用 reference_search，不能证明四入口同一命中
  的 document/revision/chunk ID 已一致。
- RECALL_VECTOR 目前只有常量声明；配置中的 semantic 明确为 disabled，
  没有语义召回、混合排序和 OpenSearch；这些属于 P5，第一版 P4 不以此作为完成条件。
- 没有 FastAPI 应用或路由，pyproject 也没有 FastAPI/uvicorn 依赖。
- AdminService 只覆盖许可、既有文档审核状态、source gap 与审计；manual_documents 只有
  schema，没有单/批上传、文本编辑、预览、查重、提交审核、发布/退回/撤回/归档/恢复
  和版本历史的生产路径。
- governance.json 当前仍有 11 个来源没有授权决策，默认授权闸门关闭。

### 4.5 评测框架应保留，当前精确分数不应成为优化目标

tests/regression/test_p4_eval_baseline.py 使用的当前标注是 provisional_machine。
它适合诊断回归，不适合 P0 发布判定。后续中文分词、URL 反查、OpenSearch、
语义召回、混合排序和人工标注都会改变分数。

在人工相关性标注和仲裁完成前，不要围绕当前临时分数做大量精调。

## 5. 已关闭或延期的事项

以下事项已经由项目负责人作出决定，不再列入下一位 Opus 的整改范围：

1. 当前仓库已经建立 Git 并推送到 Point-9/arkts-wiki；旧资产删除前没有 Git 历史，
   但第一版不恢复 scripts、decl-parser、work_legacy，也不做逐行行为对齐。
2. D:\Wiki\work 是当前唯一规范生成物目录；work_new 与 work_legacy 作为旧实验目录退役，
   不再追查当时的移动、复制或重建过程。
3. 架构中仅作为旧资产迁移目标出现的 baseline.py、mirror.py、rules_migration.py 不要求
   为了文件名对齐而补建。若未来需求重新启用，再按当时 SRS 重写当前实现。
4. P3 远程 Git 更新、定时调度、Webhook、镜像自动修复和来源状态管理延期；现有本地
   增量代码封存保留。
5. index/builder.py 属于 P5 OpenSearch/语义后端范围，当前不补空模块。发布门禁和失败隔离
   仍必须解决，但应按当前架构实现，而不是恢复旧 build_release.py。

这些决定关闭的是历史恢复与远程自动更新工作，不是对数据安全的豁免。不得删除当前 Git
基线、knowledge.db 或冻结语料。

## 6. 测试体系的真实风险

较早快照曾有约 432 项；当前 pytest 缓存记录 454 个条目，其中 unit 268、
regression 186。源码有 33 个 pytest.skip 调用点和 4 个 skipif 装饰器。
一次历史全量运行约 10 分钟并占用约 2.45 GB 内存。部分回归测试会重解析
全量语料或重建大型数据库。缺少正式验收资产时，
测试可能显示绿色但并未执行发布验收。

上一次历史全量运行结束后测试文件又被修改，因此不能用那次结果证明当前快照通过。
本次交接只应运行快速单元测试和必要的收集检查；不要为上传仓库重复跑全量套件。

本次实际运行的快速单元测试并非全绿：

- 命令：python -m pytest tests/unit -q
- 收集：268
- 结果：253 passed，15 errors
- 15 个错误均发生在 tests/unit/test_ingest_pipeline.py 的 fixture setup。
- 原因：测试夹具仍只复制 ingest_rules.json、chunking.json、retrieval.json，
  但 ConfigBundle 已把 governance.json 登记为必需配置。
- 本次按用户要求不修改任何代码或测试，因此只记录现状，不修复。

这再次证明截图中的“治理单测 22 项通过”不能外推为整个 unit 套件通过。

该问题仍需处理，但目标不是删除重型测试，而是明确运行层级和验收语义。建议分层：

    # 每次修改
    python -m pytest tests/unit -q

    # 修改相关模块
    python -m pytest tests/unit/test_ingest_pipeline.py -q
    python -m pytest tests/unit/test_service_governance.py -q

    # 阶段性诊断
    python -m pytest tests/regression/test_p4_eval_baseline.py -q

    # 阶段结束或夜间
    python -m pytest tests/regression -q

必须增加独立 acceptance/release 模式：正式验收所需数据库、快照或标注集缺失时应失败，
只有普通开发模式可以 skip。不要把 skip 计作发布通过。

## 7. 下一位 Opus 的整改顺序

### 第 1 步：建立统一发布门禁

- 为批准的 Git 来源构造正确、可点击、commit 固定的 upstream_url。
- 实现来源类型条件必填矩阵：外部/Git 必须有 upstream_url；内部原创必须有作者和
  内部固定链接；人工外部资料必须有原始 URL；所有发布内容都必须有平台、版本、许可
  和审核状态。
- 让 failures、blocking deferred、metadata_issues、许可/审核失败和结构完整性问题阻止
  发布，但不要让诊断型构建失去报告能力。
- 在 CLI、报告和测试中区分 build_ok、quality_ok 与 publishable。
- 不在当前 knowledge.db 上原地试验发布；候选构建失败时必须保持当前可用版本不变，
  至少保留一个可回退版本。

完成判据：每种来源的条件必填字段都有正反例；任何阻断问题都会使 publishable=false；
现有 Git 语料若作为第一版正式内容，其发布元数据完整率为 100%。

### 第 2 步：完成 P4 人工文档后端闭环

- 将 SRS MAN-001~011 作为第一版主要内容维护方式，不再依赖 P3 自动更新。
- 先实现可复用的人工文档服务与 CLI，再由 FastAPI 和后续 UI 调用；不得直接写数据库。
- 第一版至少支持 UTF-8 Markdown 单文件/批量导入、元数据校验、预览、查重、提交审核、
  发布、修订、退回、撤回、废弃、归档和恢复。
- 人工文档使用独立命名空间；每次修改生成新 revision，旧版本和审计记录保留。
- 发布和撤回必须同步影响搜索可见性与 AI 可用性。

完成判据：AC-MAN-01~09 的后端行为可通过服务或 CLI 验证；合法文档发布后进入搜索，
缺少元数据、许可或审核时拒绝发布，撤回后退出默认搜索且历史仍可追溯。

### 第 3 步：把 P4 核心库变成可交付服务

- 增加 FastAPI 薄封装和明确的应用入口，SearchService、AdminService、人工文档服务
  共用同一知识事实源和发布门禁。
- 补齐 document/scenario/reference/ai 四入口契约测试，实际调用 reference_search，
  校验同一命中的 document/revision/chunk ID。
- 实现平台、API Level、SDK、版本和发布时间过滤。
- 修复中文双字词等已知查询标准化缺口，并让必要工程配置证据可检索。
- OpenSearch、向量召回和混合排序继续归入 P5，不作为当前 P4 的阻塞条件。

完成判据：存在可运行的 API；四入口契约和权限行为通过；第一版必须的关键词/符号搜索、
过滤、人工文档发布与撤回形成端到端闭环。

### 第 4 步：实现 URL 规范化与精确反查

- 规范化 GitHub/GitCode/Gitee 等批准来源 URL。
- 去除无关 query/fragment，保留 ref、commit、路径和必要行号语义。
- 建立 canonical URL 到 document/revision/chunk 的索引。
- 粘贴原文链接时，精确匹配必须稳定返回 Top 1，并保留固定 snapshot_url。

完成判据：SRS URL 验收用例覆盖等价 URL、commit URL、目录/文件 URL 和无匹配情况。

### 第 5 步：拆分测试并恢复快速套件可信度

- 定义 unit、regression、acceptance/release 三层。
- 先修复测试夹具缺少 governance.json 导致的 15 个 setup error，使 tests/unit 恢复全绿。
- 正式验收所需数据库、快照或标注集缺失时必须失败；开发模式才允许 skip，报告必须
  单独列出 skip 数。
- 单模块修改只跑 unit 与相关回归；阶段出口再运行 acceptance/release 和必要重型回归。

完成判据：快速单元套件在当前提交上全绿；正式验收不会因缺少资产而显示假绿；每个
阶段报告记录 commit、配置、夹具、通过/失败/skip 数和未运行项。

### 第 6 步：保留评测框架，停止优化临时精确分数

- `test_p4_eval_baseline.py` 继续作为自指回归诊断，检索行为变化时显式更新配置版本和基线。
- 当前机器构造标注不得用于 P0 发布判定，也不得成为排序优化目标。
- 在中文分词、URL 反查和 P4 必要检索闭环稳定后，再组织双人标注、仲裁和隐藏验收集。

完成判据：临时基线只用于发现无意回归；正式发布结论只引用满足 SRS §11 的人工标注集。

### 第 7 步：修正文档状态，不重构预留 schema

- 修正 ARCHITECTURE.md 中 23/32 张表、P3 封存状态和“当前/规划”混写。
- SRS v1.3 已把远程 Git 持续同步延期到 V1，并将 2026-08-05 的执行数据标为未复验
  历史记录；后续只在范围或验收标准真正变化时继续修订。
- 未来预留表明确标注 reserved，并列出计划读写方和阶段；不要为了数字一致删除表或
  在当前迭代重构 schema。
- 本文件第 5 节的范围决策已经同步到 SRS；ARCHITECTURE 仍需标明第一版以人工上传
  维护内容、P3 远程自动更新延期。

完成判据：文档不再把空表、规划路径或封存能力写成已完成功能，且不重新开启旧资产恢复。

完成以上步骤后，再推进 P5 OpenSearch/语义检索和 P6 Web UI/AI。P6 的人工文档页面
应调用 P4 已验收的服务，不在前端重新实现另一套生命周期。

## 8. 数据库 schema 的文档偏差

src/arkts_wiki/knowledge/schema.sql 当前包含 32 张普通表，其中 schema_meta
之外有 31 张业务表；另有 2 张 FTS5 虚拟表。ARCHITECTURE.md 仍多处写 23 张表，
但它自己的表格实际列了 27 张。部分表只是未来功能预留。

静态扫描中，下列 12 张普通表没有接入生产数据库读写路径：

- baselines、sync_runs、manual_documents、ingestion_runs
- index_releases、analyzer_profiles、ai_sessions、search_queries
- feedback、eval_sets、eval_runs、exclusions

ai_drafts 与 release_profiles 仅出现在注释或 docstring。因此更准确的当前结论是：
14 张普通表尚未接入可执行生产路径。audit_events、source_gaps 和 license_policies
已经由新增的 AdminService 使用，不应再列为“完全未引用”。

“表存在”不等于“功能完成”。其中 manual_documents 尤其不能用来证明人工上传已实现；
当前它只有表定义。接手时应列出每张表的生产读写方、测试覆盖和阶段；没有生产调用的表
标记为 reserved。该问题是文档与状态管理事项，不是近期删表或重构 schema 的理由。

ARCHITECTURE.md 的源码树也混合了目标结构与当前结构。domain、sync/registry.py、
sync/git_client.py、ts_adapter.py、索引 builder/release 与 OpenSearch 等路径并不存在；
接手时必须把“当前存在”和“规划中”分开。

## 9. 明确不要重复的弯路

- 不要再把新系统限制为不得优于旧系统；历史上的 hit_at_5 <= LEGACY 已撤销。
- 不要长期保留一次性中文探针；需要的行为应进入小型冻结单测。
- 不要因单模块修改反复跑全量重型回归。
- 不要重新开启旧脚本恢复、逐行等价对照或 work_new/work_legacy 迁移追查。
- 不要把旧系统当质量上限；当前 Git 基线、SRS 条款和新验收夹具是后续判断依据。
- 不要因文件被 .gitignore 排除就删除它。
- 不要提交数据库、镜像、语料、缓存、凭据、node_modules 或测试临时库。

## 10. 快速开始

环境要求：Python 3.12+，Node.js 与 npm，Git。

    Set-Location D:\Wiki
    python -m pip install -e ".[dev]"
    npm ci --prefix tools/arkts-parser
    python -m pytest tests/unit -q

首次阅读顺序：

1. 本文。
2. ARKTS_WIKI_SRS.md 的第 3、8、9、11、12 章。
3. ARCHITECTURE.md 的第 6、9、10、12 节，但用本文纠正其状态声明。
4. src/arkts_wiki/ingest/pipeline.py 与 knowledge/assembler.py。
5. src/arkts_wiki/knowledge/store.py、writer.py 与 schema.sql。
6. src/arkts_wiki/service/search.py、service/admin.py、service/contracts.py 与
   index/backends/sqlite.py。
7. tests/unit，再按当前修改选择单个 regression 文件。
8. sync/orchestrator.py 与 sync/gitmirror.py 仅作为已封存 P3 代码阅读，不列入当前开发范围。

## 11. 给下一位 Opus 的可直接复制提示

> 先阅读 OPUS_HANDOFF.md、ARKTS_WIKI_SRS.md 和 ARCHITECTURE.md。项目采用向前收口：
> 不恢复 scripts、tools/decl-parser、work_legacy、work_new，不继续开发 P3 远程 Git 更新；
> 现有本地增量核心封存保留。第一步建立统一发布门禁，修复 upstream_url、条件必填
> 元数据、许可/审核和 publishable 假绿；第二步完成 P4 人工 Markdown 上传、修订、审核、
> 发布、撤回和恢复的服务/CLI 闭环；随后补 FastAPI、四入口契约、必要过滤、中文查询和
> URL Top 1 精确反查。OpenSearch/语义检索留到 P5。先修复 governance.json 测试夹具，
> 每次只跑 tests/unit 和相关回归，阶段出口再跑正式验收。不得移动、删除、覆盖或提交
> data、work、sync/mirrors 和 knowledge.db。

## 12. 交接时应回报的格式

下一位 Opus 完成每个步骤后，应同时报告：

1. 修改了哪些真实文件。
2. 哪个 SRS 条款或验收用例被满足。
3. 运行了哪些轻量测试，结果与 skip 数。
4. 哪些重型验证尚未运行，以及原因。
5. 是否改变 data、work、sync/mirrors 或 knowledge.db。
6. 是否触碰封存的 P3 或重新开启旧资产恢复；若是，引用新的项目范围决策。
7. 当前 build_ok、quality_ok、publishable 三种状态分别是什么。

没有这些证据，不要把阶段状态改成“已完成”。
