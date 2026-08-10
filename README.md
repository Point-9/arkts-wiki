# ArkTS Wiki

面向 ArkTS / ArkUI 开发者的可检索、可追溯知识库与 AI 助手。语料来自 OpenHarmony
官方文档、SDK 声明文件与 ArkTS 规范，全部结果可定位到固定 commit、文件路径与行号/页码。

- 需求规格：[ARKTS_WIKI_SRS.md](ARKTS_WIKI_SRS.md)（v1.8）
- 架构与实施记录：[ARCHITECTURE.md](ARCHITECTURE.md)（v1.2）
- 对外 HTTP 契约：[schemas/openapi.json](schemas/openapi.json)

## 现状

后端（L0—L5）已完成并通过 867 个测试。前端（L6，附录 C 九个页面）尚未开始。

| 层 | 内容 | 状态 |
|---|---|---|
| L1—L3 摄取与知识 | 5 条解析链路、10,619 文档 / 164,631 切片 / 26,259 符号 | 已完成 |
| L4 索引 | SQLite FTS5 + OpenSearch 双后端、关键词/符号/语义三通道、特征重排 | 已完成 |
| L5 服务 | 统一检索、AI 助手、文档读取、目录、治理、人工文档上传 | 已完成 |
| L6 应用 | 附录 C 九个页面 | **未开始** |

检索质量（`retrieval-0.4.0-m1`，40 条评测用例）：

| 指标 | 数值 |
|---|---:|
| Hit@1 / Hit@3 / Hit@5 | 0.9118 / 0.9706 / 1.0 |
| MRR / nDCG@10 | 0.9471 / 0.9629 |
| 来源可追溯率 | 1.0 |
| 正确无结果率 / 错误零结果率 | 1.0 / 0.0 |

标注为机器构造的临时标注（`provisional_machine`），按 SRS §11 不得用于 P0 验收。

## 运行

```bash
pip install -e ".[dev,http,semantic,opensearch]"
python -m pytest tests                       # 867 用例
```

检索与 AI 需要本地知识库与发布资产（`work/`，未纳入版本控制，见下方"数据不在仓库里"）：

```bash
python -m arkts_wiki.cli.ingest              # 构建知识库
python -m arkts_wiki.cli.release --db work/knowledge.db --work work build --embed
python -m arkts_wiki.cli.serve --ai --port 8000
```

AI 助手需要 `DEEPSEEK_API_KEY` 环境变量。未设置时 AI 路由返回附录 G 的
`authentication_failed`，检索不受影响。

导出前端所需的接口契约：

```bash
python -m arkts_wiki.cli.serve --export-openapi schemas/openapi.json
```

## 数据不在仓库里

`data/`（32 GB 只读语料）、`work/`（8.5 GB 知识库与发布资产）、`sync/mirrors/`
（2.4 GB 裸镜像）均不纳入版本控制。仓库只保存代码、配置、规则与基线清单，
共约 9 MB。语料按 `config/m0_sources.json` 的固定 commit 重建。

`data/` 是**只读证据区**（MIG-002）：同步、解析、索引与发布均不得向其写入。

## 已知阻塞项

| 事项 | 影响 |
|---|---|
| MAN-006：`documents.upstream_url` 全为 NULL | 发布闸门拦下全部 190,890 条可展示知识，发布无法激活 |
| §11.2 的 AI 质量门槛 | 需隐藏验收集与人工 0—3 分级标注，当前不具备 |
| 语义通道相关性标定 | 实测无可用绝对阈值（见 ARCHITECTURE §8.3），向量仅参与融合排序 |
| MAN-010 发布后 60 秒可检索 | 已批准偏差：全量重建 196.8 秒 |

完整清单见 ARCHITECTURE §10。
