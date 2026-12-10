"""Solvation step."""

from __future__ import annotations

from mdkit import topology
from mdkit.steps.base import Step


class SolvateStep(Step):
    name = "solvate"
    version = "26.1210.1"
    description = "gmx solvate 添加溶剂（拓扑副本自包含，模板不被修改）"
    passthrough_extra_args = True
    inputs = ["box_gro"]
    outputs = [
        ("solv_gro", "{system}_solv.gro", False),
        ("solvated_top", "{system}_solv.top", False),
    ]
    param_schema = {
        "solvent": {"type": str, "default": "spc216.gro"},
        "extra_args": {"type": str, "default": ""},
    }
    env_requirements = ["gmx"]

    def run(self, ctx) -> None:
        self.execute(ctx)

    def actions(self, ctx):
        if self._uses_cosolvent(ctx):
            top = ctx.get_input("mixed_top")
        else:
            top = ctx.registry.require_top(self.name)
        solv_top = ctx.register_output(
            "solvated_top", "%s_solv.top" % ctx.system.name
        )
        return [
            ("py", topology.absolutize_includes, (top, solv_top), {})
        ] + [tuple(item) for item in super().actions(ctx)]

    def build_commands(self, ctx):
        box = ctx.get_input("mixed_gro" if self._uses_cosolvent(ctx) else "box_gro")
        solv_gro = ctx.register_output("solv_gro", "%s_solv.gro" % ctx.system.name)
        solv_top = ctx.register_output(
            "solvated_top", "%s_solv.top" % ctx.system.name
        )
        return [
            (
                "gmx",
                [
                "solvate",
                "-cp",
                box,
                "-cs",
                ctx.params["solvent"],
                "-o",
                solv_gro,
                "-p",
                solv_top,
                ],
                None,
            )
        ]

    def resolve_inputs(self, system, registry=None) -> list:
        top = "complex_top" if system.has_ligands else "topol_top"
        if registry is not None and registry.get("posre_top"):
            top = "posre_top"
        return ["box_gro", top]

    @staticmethod
    def _uses_cosolvent(ctx) -> bool:
        if ctx.workflow is None or ctx.spec is None:
            return False
        return any(
            spec.index < ctx.spec.index and spec.name == "cosolvent"
            for spec in ctx.workflow.steps
        )

    def resolve_inputs_for(
        self,
        system,
        registry=None,
        *,
        step_spec=None,
        workflow=None,
        chain_prev: bool = False,
    ) -> list:
        uses_cosolvent = (
            workflow is not None
            and step_spec is not None
            and any(
                spec.index < step_spec.index and spec.name == "cosolvent"
                for spec in workflow.steps
            )
        )
        if uses_cosolvent:
            return ["mixed_gro", "mixed_top"]
        return self.resolve_inputs(system, registry)
