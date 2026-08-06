# ArkTS Wiki：下一位 Opus 接手与收口文档

更新时间：2026-08-06（Asia/Shanghai）

项目根目录：D:\Wiki

新远端仓库：https://github.com/Point-9/arkts-wiki

仓库可见性：Private

规范项目名：arkts-wiki

> 重要：Point-9/arkui_wiki 是另一个项目。不得从该仓库合并、恢复或复制历史。

## 0. 接手后的第一条执行指令

> 暂停新增功能和删除操作。先做收口审计：核对已删除的 scripts、
> tools/decl-parser、work_legacy 是否均有真实存在的替代实现；列出缺失模块；
> 确认 work_new 到 work 的迁移；修复元数据发布门禁；拆分单元与全量回归测试。
> 未经确认不得继续删除文件。

在完成第 7 节的收口顺序前，不要把新的搜索功能、OpenSearch、UI 或 AI 功能插入当前迭代。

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
| D:\Wiki\work_new | 不存在 | 必须确认它迁移到 work 的依据 |
| D:\Wiki\work_legacy | 不存在 | 已删除，且当前 Git 无法恢复其历史 |
| D:\Wiki\scripts | 不存在 | 已删除，需核对或从本项目独立备份恢复 |
| D:\Wiki\tools\decl-parser | 不存在 | 已删除，需核对与 arkts-parser 的等价范围 |

根目录 .gitignore 已明确排除 data、work、sync/mirrors、数据库、缓存、凭据和依赖目录。
不要为了“让 Git 状态干净”去移动或删除被忽略的数据。

## 3. 当前真实阶段状态

| 阶段 | 当前判断 | 说明 |
| --- | --- | --- |
| P0 地基 | 基本可用 | schema、identity、错误、日志、指标、锁、安全和测试骨架已经存在。 |
| P1 摄取重构 | 基本可用 | ParserRegistry、常驻 Node 解析服务、缓存和多类解析器已经存在。 |
| P2 知识层与存储 | 核心可用，但发布门禁不完整 | SQLite 知识层、tombstone、关系和完整性检查已存在；元数据缺失尚未阻止发布。 |
| P3 增量链路 | 增量核心完成；远程同步与运行入口未完成 | ChangeSet、增量摄取、锁、幂等、本地镜像夹具和 SyncOrchestrator 已存在；尚不能独立创建、修复、fetch 远端镜像，也没有真实定时器或 webhook 入口。 |
| P4 服务层 | 进行中，属于 SQLite 原型 | SearchService 和 AdminService 已存在；无 FastAPI 薄封装，搜索能力仍不满足完整验收。 |
| P5 索引后端 | 未开始 | 无 OpenSearch 与语义检索。 |
| P6 应用层 | 未开始 | 无 Web UI 与完整 AI 助手。 |

ARCHITECTURE.md 第 10 节把 P3 标成“已完成”。接手时应改成上表的更准确表述，
避免把“能处理已更新镜像”误写成“能从远端完成同步”。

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

### 4.2 P3 仍依赖已经准备好的本地镜像

- src/arkts_wiki/sync/gitmirror.py 只有受控的 git -C 调用和读取提交、tree、blob 的能力。
- src/arkts_wiki/sync/orchestrator.py 在镜像不存在时直接记录 unavailable。
- 当前生产源码没有实际的 git clone、git fetch、镜像修复、定时调度器或 webhook 服务入口。
- orchestrator 能规划差异、调用增量管线并推进 refs/wiki/prev，这部分应保留。

因此 P3 的准确状态是：

> 增量数据链路和本地镜像编排完成；远程镜像获取、刷新、修复和运行触发待完成。

### 4.3 元数据问题仍会“假通过”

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

这不满足 SRS 的外部/Git 来源 upstream_url 必填和已发布知识元数据完整率 100% 要求。
在修复前，“知识库校验通过”不能解释为“可发布”。

### 4.4 P4 仍是基础检索骨架

当前值得保留的部分：

- 四个入口共用 SearchResponse/SearchHit 契约。
- SQLite FTS 与符号通道已经封装成后端接口。
- 权威等级、版本、授权和状态过滤已有基础结构。
- 场景搜索能返回缺失证据类型。

尚未达到 SRS 的部分：

- 粘贴原文 URL 的规范化与 Top 1 精确反查未实现。
- 中文词项长度小于 3 会被 analysis.py 直接丢弃，双字词因此存在已知召回缺口。
- 必要工程配置证据尚不能稳定作为可搜索文档召回。
- 场景搜索与普通文档搜索仍高度同质。
- RECALL_VECTOR 目前只有常量声明；配置中的 semantic 明确为 disabled，
  没有语义召回、混合排序和 OpenSearch。
- 没有 FastAPI 薄封装。
- AdminService 不是完整的人工上传、审核、发布 API。
- governance.json 当前仍有 11 个来源没有授权决策，默认授权闸门关闭。

### 4.5 评测框架应保留，当前精确分数不应成为优化目标

tests/regression/test_p4_eval_baseline.py 使用的当前标注是 provisional_machine。
它适合诊断回归，不适合 P0 发布判定。后续中文分词、URL 反查、OpenSearch、
语义召回、混合排序和人工标注都会改变分数。

在人工相关性标注和仲裁完成前，不要围绕当前临时分数做大量精调。

## 5. 删除与迁移风险

ARCHITECTURE.md 第 12 节声称旧资产“迁移已全部完成”，但列出的多个目标文件不存在：

| 文档声称的替代模块 | 当前状态 | 接手动作 |
| --- | --- | --- |
| sync/baseline.py | 不存在 | 核对 baseline 清单生成逻辑是否在其他模块；SRS BAS-003 要求审计脚本版本化。 |
| sync/mirror.py | 不存在 | gitmirror.py 只读已有镜像，不等价于镜像创建、fetch 与修复。 |
| knowledge/rules_migration.py | 不存在 | 核对 sync/rules 的生成来源与 MIG-004 幂等迁移能力。 |
| index/builder.py | 不存在 | SQLite 查询后端不等价于索引构建与发布。 |
| index/release.py | 不存在 | 原子发布、回滚与 release manifest 尚无完整实现。 |
| tools/arkts-parser | 存在 | 需用冻结夹具证明它覆盖旧 decl-parser 的必要语义。 |

处理原则：

1. 不再删除任何文件。
2. 先在外部备份、旧会话产物或本项目快照中查找已删除资产。
3. 恢复时放入独立隔离目录或恢复分支，先做行为对照，再决定合并。
4. 不得从 Point-9/arkui_wiki 恢复；它是另一个项目。
5. 找不到旧脚本时，按 SRS 重建最小可审计工具，并明确记录“重建”而非“已迁移”。

特别是基线审计：SRS 仍引用已经删除的 scripts/baseline_audit.py，
而 BAS-003 明确要求“基线清单、审计脚本、口径定义”一并版本化。
当前仓库只有 baseline 产物，没有可重跑的审计脚本，不能视为满足 BAS-003。

## 6. 测试体系的真实风险

较早快照曾有约 432 项；当前 pytest 缓存记录 454 个条目，其中 unit 268、
regression 186。源码有 33 个 pytest.skip 调用点和 3 个 skipif 装饰器。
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

建议分层：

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

### 第 1 步：完成 Git 与资产收口

- 确认新仓库 Point-9/arkts-wiki 的 main 分支与本地 D:\Wiki 对应。
- 检查 git status 和 git check-ignore，确保 data、work、sync/mirrors、node_modules、
  数据库和凭据未被跟踪。
- 给 scripts、decl-parser、work_legacy 和 work_new 做一张“已恢复 / 确认替代 /
  无法恢复”的审计表。
- 在证据成立前，把 ARCHITECTURE.md 的“迁移已全部完成”改成真实状态。

完成判据：任何删除都有可恢复来源；任何“已迁移”都有真实模块和等价测试。

### 第 2 步：固定唯一工作目录

- 明确 D:\Wiki\work 为当前唯一生成物目录。
- 记录 work_new 消失与 work\knowledge.db 形成的迁移依据、时间、校验值和回滚办法。
- 所有 CLI、配置、测试和文档只引用一个规范工作目录。

完成判据：没有隐式 work_new 依赖，knowledge.db 的角色和重建方式写入文档。

### 第 3 步：修复元数据与发布门禁

- 为批准的 Git 来源构造正确、可点击、commit 固定的 upstream_url。
- 实现来源类型条件必填矩阵；内部原创可使用 not_applicable，外部/Git 不得缺失。
- 让 metadata_issues 阻止发布，但不要让诊断型构建失去报告能力。
- 在 CLI、报告和测试中区分 build_ok、quality_ok 与 publishable。

完成判据：外部/Git 已发布记录 upstream_url 完整率为 100%；任何缺失都会使
publishable=false，并有明确错误样本。

### 第 4 步：实现 URL 规范化与精确反查

- 规范化 GitHub/GitCode/Gitee 等批准来源 URL。
- 去除无关 query/fragment，保留 ref、commit、路径和必要行号语义。
- 建立 canonical URL 到 document/revision/chunk 的索引。
- 粘贴原文链接时，精确匹配必须稳定返回 Top 1，并保留固定 snapshot_url。

完成判据：SRS URL 验收用例覆盖等价 URL、commit URL、目录/文件 URL 和无匹配情况。

### 第 5 步：补齐 P3 远程同步

- 实现受控 mirror clone、fetch、验证、损坏修复和 remote/ref 防回退检查。
- 禁用 hooks、交互凭据提示、自动 gc 和来源代码执行。
- 提供手动 CLI；再接定时调度和 webhook 触发入口。
- 网络或镜像失败时，当前发布版本保持不变。

完成判据：从空同步区开始可完成批准来源同步；无变化不重建；非快进或 remote 变化会暂停。

### 第 6 步：拆分测试与修正文档

- 定义 unit、regression、acceptance/release 三层。
- 修正 ARCHITECTURE.md 中 23/32 张表、P3 状态和不存在的迁移目标。
- 修正 SRS 内部的陈旧状态：第 102 行仍写 MIG-004 待完成而后文已写完成；
  第 372 行的“待完成”语气与紧随其后的完成记录冲突；历史快照必须标出日期。
- 32 张表中未来预留表应明确标注“schema 已存在、功能未实现”。
- 人工评测集完成前，冻结框架而不是临时精确分数。

### 第 7 步：再推进完整 P4/P5

先完成 URL 精确反查和中文分词，再考虑 OpenSearch、语义召回、混合排序、
FastAPI 与 UI。每一步都必须使用人工评测集和发布门禁验证。

## 8. 数据库 schema 的文档偏差

src/arkts_wiki/knowledge/schema.sql 当前包含 32 张普通表，其中 schema_meta
之外有 31 张业务表；另有 2 张 FTS5 虚拟表。ARCHITECTURE.md 仍多处写 23 张表，
但它自己的表格实际列了 27 张。部分表只是未来功能预留。

静态扫描中，下列 11 张表名在生产 Python 完全没有引用：

- baselines、sync_runs、manual_documents、ingestion_runs
- index_releases、analyzer_profiles、ai_sessions、search_queries
- feedback、eval_sets、eval_runs

ai_drafts 与 release_profiles 仅出现在注释或 docstring。因此更准确的当前结论是：
13 张表尚未接入可执行生产路径。audit_events、source_gaps 和 license_policies
已经由新增的 AdminService 使用，不应再列为“完全未引用”。

“表存在”不等于“功能完成”。接手时应列出每张表的生产读写方、测试覆盖和阶段；
没有生产调用的表标记为 reserved，不要为了让数字一致而删除 schema。

ARCHITECTURE.md 的源码树也混合了目标结构与当前结构。domain、sync/registry.py、
sync/git_client.py、ts_adapter.py、索引 builder/release 与 OpenSearch 等路径并不存在；
接手时必须把“当前存在”和“规划中”分开。

## 9. 明确不要重复的弯路

- 不要再把新系统限制为不得优于旧系统；历史上的 hit_at_5 <= LEGACY 已撤销。
- 不要长期保留一次性中文探针；需要的行为应进入小型冻结单测。
- 不要因单模块修改反复跑全量重型回归。
- 不要围绕旧脚本语义先写一套测试，迁移后再全部改名重写；先冻结行为契约。
- 不要把旧系统当质量上限。旧对照的价值是发现遗漏来源、章节和关系。
- 不要因文件被 .gitignore 排除就删除它。
- 不要提交数据库、镜像、语料、缓存、凭据、node_modules 或测试临时库。
- 不要把 Point-9/arkui_wiki 当作本项目上游或备份。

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
5. src/arkts_wiki/sync/orchestrator.py 与 sync/gitmirror.py。
6. src/arkts_wiki/service/search.py、service/admin.py 与 index/backends/sqlite.py。
7. tests/unit，再按当前修改选择单个 regression 文件。

## 11. 给下一位 Opus 的可直接复制提示

> 先阅读 OPUS_HANDOFF.md、ARKTS_WIKI_SRS.md 和 ARCHITECTURE.md。暂停新增功能和删除。
> 先核对 scripts、tools/decl-parser、work_legacy、work_new 的恢复或迁移证据，
> 并把文档中的不存在模块与 23/32 表偏差修正。随后只处理元数据发布门禁：
> 修复外部/Git 来源 upstream_url，让 metadata_issues 阻止发布，并为 URL
> 规范化与 Top 1 精确反查建立最小闭环。每次只跑 tests/unit 和相关测试；
> 不运行全量回归，除非到阶段结束。不得读取、移动、删除或提交 data、work、
> sync/mirrors；Point-9/arkui_wiki 与本项目无关。

## 12. 交接时应回报的格式

下一位 Opus 完成每个步骤后，应同时报告：

1. 修改了哪些真实文件。
2. 哪个 SRS 条款或验收用例被满足。
3. 运行了哪些轻量测试，结果与 skip 数。
4. 哪些重型验证尚未运行，以及原因。
5. 是否改变 data、work、sync/mirrors 或 knowledge.db。
6. 新增、删除或恢复了什么，恢复来源是否可追溯。
7. 当前 build_ok、quality_ok、publishable 三种状态分别是什么。

没有这些证据，不要把阶段状态改成“已完成”。
