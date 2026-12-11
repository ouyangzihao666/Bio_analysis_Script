"""Invoke a mdkit module-level function from the shell.

``mdkit plan --script`` 把步骤里的纯 Python 处理写成
``python3 -m mdkit.call <module> <func> --args '<json>'``，调用的是步骤
模块里同一个模块级函数，因此脚本与 ``mdkit run`` 共用一份实现。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location


def _load(target: str):
    """模块名或 ``.py`` 文件路径都能加载（外部步骤按文件路径传入）。"""
    if target.endswith(".py") or os.path.isfile(target):
        path = os.path.abspath(target)
        name = "mdkit_called_" + os.path.basename(path)[:-3]
        spec = spec_from_file_location(name, path)
        module = module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    return import_module(target)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mdkit.call",
        description="调用 mdkit 模块级函数（供 plan 生成的脚本使用）",
    )
    parser.add_argument(
        "module", help="模块名（mdkit.steps.traj_correct）或 .py 文件路径"
    )
    parser.add_argument("func", help="模块级函数名")
    parser.add_argument("--args", default="[]", help="位置参数的 JSON 数组")
    parser.add_argument("--kwargs", default="{}", help="关键字参数的 JSON 对象")
    parser.add_argument(
        "--expand-env",
        action="store_true",
        help="递归展开字符串参数中的 $VAR / ${VAR}",
    )
    ns = parser.parse_args(argv)
    module = _load(ns.module)
    try:
        func = getattr(module, ns.func)
    except AttributeError:
        parser.error("模块 %s 中没有函数 %s" % (ns.module, ns.func))
    args = json.loads(ns.args)
    kwargs = json.loads(ns.kwargs)
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        parser.error("--args 必须是 JSON 数组，--kwargs 必须是 JSON 对象")
    if ns.expand_env:
        args = _expand_env(args)
        kwargs = _expand_env(kwargs)
    func(*args, **kwargs)
    return 0


def _expand_env(value):
    if isinstance(value, str):
        return os.path.expandvars(value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


if __name__ == "__main__":
    sys.exit(main())
