"""Step registry: auto-discover built-in and external steps."""

from __future__ import annotations

import importlib.util
import inspect
import os
import pkgutil
import sys
from typing import Dict, Optional

from mdkit.exceptions import ConfigError
from mdkit.steps.base import Step
from mdkit.versioning import validate_version


_BUILTIN_CACHE: Optional[Dict[str, Step]] = None
_EXTERNAL_CACHE: Dict[str, Dict[str, Step]] = {}


def _iter_step_classes(module, strict_version: bool = True):
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if (
            issubclass(obj, Step)
            and obj is not Step
            and getattr(obj, "name", "")
        ):
            if strict_version:
                validate_version(obj.version, "步骤 %s 的 version" % obj.name)
            yield obj


def _load_module(module_name: str, path: str):
    """Exec ``path`` as ``module_name`` and register it in ``sys.modules``.

    注册后再 exec_module：模块内部的相对引用（以及 dataclass 之类的
    sys.modules 查找）才能正常工作，重复加载也拿到同一个模块对象。
    """
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def load_builtin_steps() -> Dict[str, Step]:
    global _BUILTIN_CACHE
    if _BUILTIN_CACHE is not None:
        return _BUILTIN_CACHE
    steps = {}
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    for mod_info in pkgutil.iter_modules([pkg_dir]):
        if mod_info.name == "base":
            continue
        module = _load_module(
            "mdkit.steps." + mod_info.name,
            os.path.join(pkg_dir, mod_info.name + ".py"),
        )
        for cls in _iter_step_classes(module, strict_version=True):
            instance = cls()
            steps[instance.name] = instance
    _BUILTIN_CACHE = steps
    return steps


def load_external_steps(steps_dir: Optional[str]) -> Dict[str, Step]:
    steps = {}
    if not steps_dir:
        return steps
    if not os.path.isdir(steps_dir):
        raise ConfigError("外部步骤目录不存在: %s" % steps_dir)
    key = os.path.abspath(steps_dir)
    cached = _EXTERNAL_CACHE.get(key)
    if cached is not None:
        return cached
    for fname in sorted(os.listdir(steps_dir)):
        if not fname.endswith(".py") or fname.startswith("_"):
            continue
        path = os.path.join(steps_dir, fname)
        module_name = "mdkit_external_" + fname[:-3]
        module = _load_module(module_name, path)
        # 外部脚本兼容历史版本格式；新外部步骤仍推荐使用 YY.MMDD.N。
        for cls in _iter_step_classes(module, strict_version=False):
            instance = cls()
            steps[instance.name] = instance
    _EXTERNAL_CACHE[key] = steps
    return steps


def load_steps(steps_dir: Optional[str] = None) -> Dict[str, Step]:
    # 复制一份：内置结果是缓存对象，直接合并外部步骤会污染缓存。
    steps = dict(load_builtin_steps())
    external = load_external_steps(steps_dir)
    for name, step in external.items():
        steps[name] = step
    return steps
