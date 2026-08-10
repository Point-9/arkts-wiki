"""AI 助手命令行入口：``python -m arkts_wiki.cli.ask``。

    $env:DEEPSEEK_API_KEY = "<密钥>"
    python -m arkts_wiki.cli.ask "怎么让长列表滚动不卡"

与 HTTP 入口共用同一个 :class:`AIService`，因此两条路径的边界、引用装配和资源
上限完全一致——不共用就会出现"命令行能问出来、HTTP 问不出来"的差异。

默认**不保存**回答（AIA-009）；``--save`` 才写入 ``ai_drafts``。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from ..config import ConfigBundle
from ..logging_setup import configure
from ..service.ai import AIRequest
from ..service.ai_contracts import AIResponse, AIServiceError
from .common import open_search_service
from .serve import build_ai_service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="向 ArkTS Wiki AI 助手提问")
    parser.add_argument("question")
    parser.add_argument("--config", default="config")
    parser.add_argument("--db", default=os.path.join("work", "knowledge.db"))
    parser.add_argument("--work", default="work")
    parser.add_argument("--release", dest="release_id", default=None)
    parser.add_argument("--material", default="", help="随问题提交的日志或代码片段")
    parser.add_argument("--save", action="store_true", help="保存为建议草稿（AIA-009）")
    parser.add_argument("--json", action="store_true", help="输出完整契约体而非人读格式")
    parser.add_argument("--log", default=None)
    args = parser.parse_args(argv)

    configure(log_file=args.log)
    configs = ConfigBundle(args.config)
    search_service, backend = open_search_service(
        db_path=args.db, work_root=args.work, configs=configs, release_id=args.release_id
    )
    try:
        ai = build_ai_service(configs, search_service, args.db)
        request = AIRequest(question=args.question, user_material=args.material)
        try:
            response = _run(ai, request, stream=not args.json)
        except AIServiceError as exc:
            body = exc.to_response("cli").to_dict()
            print(json.dumps(body, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2

        if args.json:
            print(json.dumps(response.to_dict(), ensure_ascii=False, indent=2))
        else:
            _print_tail(response)

        if args.save:
            print(f"\n已保存草稿: {ai.save_draft(request, response)}（未审核）")
    finally:
        backend.close()
    return 0


def _run(ai, request: AIRequest, *, stream: bool) -> AIResponse:
    if not stream:
        return ai.ask(request)
    final: AIResponse | None = None
    for event in ai.stream(request):
        if isinstance(event, AIResponse):
            final = event
        else:
            print(event, end="", flush=True)
    print()
    assert final is not None
    return final


def _print_tail(response: AIResponse) -> None:
    if response.citations:
        print("\n来源：")
        for citation in response.citations:
            location = citation.locator or citation.section_path or ""
            version = f"（{citation.applicable_version}）" if citation.applicable_version else ""
            print(f"  [{citation.index}] {citation.title}{version} {location}")
            print(f"       {citation.snapshot_url}")
    for notice in response.notices:
        print(f"\n提示：{notice}")


if __name__ == "__main__":
    raise SystemExit(main())
