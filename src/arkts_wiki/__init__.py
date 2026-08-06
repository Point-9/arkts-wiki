"""ArkTS 开发者 Wiki 系统。

分层与契约见 ARCHITECTURE.md。本包内的依赖方向严格自上而下：
    sync -> ingest -> knowledge -> index -> service
横切模块（identity/errors/safety/locks/logging_setup/metrics/config）可被任意层引用，
但其自身不得引用任何层。
"""

__version__ = "0.1.0"
