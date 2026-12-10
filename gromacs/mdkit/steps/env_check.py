"""Environment check step."""

from __future__ import annotations

from mdkit import doctor
from mdkit.exceptions import StepError
from mdkit.steps.base import Step


class EnvCheckStep(Step):
    name = "env_check"
    version = "26.0918.1"
    description = "检查 gmx、PyYAML 与所需工具是否可用"
    inputs = []
    outputs = []
    param_schema = {"tools": {"type": "list", "default": []}}

    def run(self, ctx) -> None:
        report = doctor.check_environment(tools=ctx.params.get("tools") or [])
        for check in report["checks"]:
            level = "OK" if check["ok"] else ("ERROR" if check["required"] else "WARN")
            ctx.log.info("[env] %s %s: %s", level, check["name"], check["detail"])
        # 只有 doctor 标为 required 的项才让步骤失败；tools 里列出的工具
        # 都是 required=False（WARN），缺了只提示，不阻断——否则复合物
        # 工作流会因为缺 pymol 在第一步就报「缺少必需项」，报错位置与
        # 真实原因错位。
        missing_required = [
            c["name"] for c in report["checks"] if c["required"] and not c["ok"]
        ]
        missing_optional = [
            c["name"] for c in report["checks"] if not c["required"] and not c["ok"]
        ]
        if missing_optional:
            ctx.log.warning(
                "[env] 以下可选工具缺失（相关步骤会在执行时报错）: %s",
                ", ".join(missing_optional),
            )
        if missing_required:
            raise StepError(
                "环境检查失败，缺少必需项: %s" % ", ".join(missing_required)
            )
