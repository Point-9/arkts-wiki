# arkts-wiki

面向 ArkTS/ArkUI 开发者的可检索、可追溯知识库系统。

当前项目仍处于实现与收口阶段。接手开发前请先阅读
[OPUS_HANDOFF.md](OPUS_HANDOFF.md)，并以
[ARKTS_WIKI_SRS.md](ARKTS_WIKI_SRS.md) 的 P0 要求作为发布门槛。

## 仓库边界

- 版本化：源码、测试、配置、schema、基线清单、规则和设计文档。
- 不版本化：data、work、sync/mirrors、数据库、上游仓库对象、缓存和依赖目录。
- D:\Wiki\data 是只读证据区；D:\Wiki\work 是当前生成物与数据库工作区。

本仓库与 Point-9/arkui_wiki 是两个不同项目，不得混用历史、代码或数据。
