"""检索诊断留痕（NFR-OBS-003 / SRS §9.1）。

``search_queries`` 只保存查询**指纹**与诊断元数据，不保存查询正文——
用户粘贴的错误日志与代码片段常含敏感信息，而排障需要的是「同一类查询是否变差」，
指纹足够回答这个问题。

调用方身份（文档搜索 / 组件规范视图 / AI 工具）写在这里而不是响应里：
它是诊断事实，不是契约字段。一旦进入响应，就会有人按调用方裁剪字段，
而那正是 SEA-014 明令禁止的。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

from ..identity import hash_parts

__all__ = ["knowledge_query_log"]


def knowledge_query_log(store: Any) -> Any:
    """返回把检索诊断写入 ``search_queries`` 的回调。"""

    def record(entry: Mapping[str, Any]) -> None:
        created_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        store.upsert(
            "search_queries",
            [
                {
                    # query_id 由检索参数确定性导出，同一查询重复调用会落到同一行；
                    # 追加一个调用序列会让「同一查询的历史表现」无法直接比对。
                    "query_id": hash_parts(
                        "search_query", str(entry["query_id"]), created_at, length=20
                    ),
                    "query_fingerprint": entry["query_fingerprint"],
                    "entry_type": entry["entry_type"],
                    "filters_json": json.dumps(entry["filters"], ensure_ascii=False),
                    "channels_json": json.dumps(entry["channels"], ensure_ascii=False),
                    "result_count": entry["result_count"],
                    "release_id": entry["release_id"],
                    "created_at": created_at,
                }
            ],
        )

    return record
