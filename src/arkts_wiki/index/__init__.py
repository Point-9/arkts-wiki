"""L4 索引层：派生检索资产构建、发布与检索后端。"""

from __future__ import annotations

from .builder import (
    INDEX_BUILDER_VERSION,
    BuildResult,
    IndexBuilder,
    ReleaseRegistry,
    release_dir,
)
from .facets import FACET_SCHEMA_VERSION
from .platforms import PLATFORM_UNKNOWN, PlatformApplicabilityResolver

__all__ = [
    "FACET_SCHEMA_VERSION",
    "INDEX_BUILDER_VERSION",
    "PLATFORM_UNKNOWN",
    "BuildResult",
    "IndexBuilder",
    "PlatformApplicabilityResolver",
    "ReleaseRegistry",
    "release_dir",
]
