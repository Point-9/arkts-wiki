"""测试用配置目录。

夹具必须复制**全部已登记配置**而不是手写一个子集：新增一项版本化配置时，
手写子集会让所有用夹具的测试在与被测行为无关的地方一起失败
（实测发生过一次：新增 governance.json 后 15 个摄取用例集体报「缺少配置文件」）。
"""

from __future__ import annotations

import os
import shutil

from arkts_wiki.config import _KNOWN_CONFIGS

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIG_DIR = os.path.join(REPO_ROOT, "config")

__all__ = ["copy_configs", "CONFIG_DIR"]


def copy_configs(target_dir: str, *, skip: tuple[str, ...] = ()) -> str:
    """把仓库内的版本化配置复制到临时目录。

    ``skip`` 用于测试自行改写的配置（通常是 m0_sources.json）。
    """
    os.makedirs(target_dir, exist_ok=True)
    for name in _KNOWN_CONFIGS:
        if name in skip:
            continue
        shutil.copyfile(os.path.join(CONFIG_DIR, name), os.path.join(target_dir, name))
    return target_dir
