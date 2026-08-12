"""本地单管理员凭据初始化工具；明文密码只从终端读取。"""

from __future__ import annotations

import argparse
import getpass

from ..service.auth import hash_password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ArkTS Wiki 本地管理员凭据工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hash-password", help="交互生成 ARKTS_WIKI_ADMIN_PASSWORD_HASH")
    args = parser.parse_args(argv)
    if args.command == "hash-password":
        first = getpass.getpass("管理员密码（至少 12 字节）: ")
        second = getpass.getpass("再次输入: ")
        if first != second:
            parser.error("两次输入的密码不一致")
        print(hash_password(first))
        return 0
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
