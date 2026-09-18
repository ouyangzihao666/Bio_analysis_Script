"""env_check severity: only `required` checks may fail the step."""

from __future__ import annotations

import logging
import unittest
from unittest.mock import patch

from mdkit.exceptions import StepError
from mdkit.steps.env_check import EnvCheckStep


class _Log:
    def __init__(self):
        self.warnings = []

    def info(self, *a, **k):
        pass

    def warning(self, fmt, *a, **k):
        self.warnings.append(fmt % a if a else fmt)


class _Ctx:
    def __init__(self, tools):
        self.params = {"tools": tools}
        self.log = _Log()


def _report(checks):
    return {"mdkit_version": "test", "checks": checks, "exit_code": 0}


class EnvCheckTests(unittest.TestCase):
    def test_missing_optional_tool_does_not_fail(self):
        """缺 pymol 这类可选工具只应告警：复合物工作流第一步不该因此失败。"""
        report = _report([
            {"name": "PyYAML", "ok": True, "detail": "", "required": True},
            {"name": "gmx", "ok": True, "detail": "", "required": True},
            {"name": "工具 pymol", "ok": False, "detail": "未找到", "required": False},
        ])
        ctx = _Ctx(["pymol"])
        with patch("mdkit.steps.env_check.doctor.check_environment", return_value=report):
            EnvCheckStep().run(ctx)  # 不应抛错
        self.assertTrue(ctx.log.warnings, "缺少可选工具时应输出告警日志")
        self.assertIn("pymol", "".join(ctx.log.warnings))

    def test_missing_required_check_fails(self):
        report = _report([
            {"name": "PyYAML", "ok": True, "detail": "", "required": True},
            {"name": "gmx", "ok": False, "detail": "未找到", "required": True},
        ])
        with patch("mdkit.steps.env_check.doctor.check_environment", return_value=report):
            with self.assertRaises(StepError) as cm:
                EnvCheckStep().run(_Ctx([]))
        self.assertIn("gmx", str(cm.exception))
        self.assertIn("缺少必需项", str(cm.exception))

    def test_required_message_excludes_optional_tools(self):
        report = _report([
            {"name": "gmx", "ok": False, "detail": "未找到", "required": True},
            {"name": "工具 pymol", "ok": False, "detail": "未找到", "required": False},
        ])
        with patch("mdkit.steps.env_check.doctor.check_environment", return_value=report):
            with self.assertRaises(StepError) as cm:
                EnvCheckStep().run(_Ctx(["pymol"]))
        self.assertNotIn("pymol", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
