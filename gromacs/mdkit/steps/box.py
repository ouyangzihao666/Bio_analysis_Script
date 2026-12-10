"""Define the simulation box (editconf)."""

from __future__ import annotations

from mdkit.steps.base import Step


class BoxStep(Step):
    name = "box"
    version = "26.0829.1"
    description = "editconf 定义模拟盒子"
    passthrough_extra_args = True
    inputs = []
    outputs = [("box_gro", "{system}_waterbox.gro", False)]
    param_schema = {
        "box_type": {
            "type": str,
            "default": "cubic",
            "choices": ["cubic", "dodecahedron", "octahedron", "triclinic"],
        },
        "box_distance": {"type": float, "default": 1.2},
        "center": {"type": bool, "default": True},
        "extra_args": {"type": str, "default": ""},
    }
    env_requirements = ["gmx"]

    def run(self, ctx) -> None:
        self.exec_commands(ctx)

    def build_commands(self, ctx):
        src = ctx.registry.require_structure(self.name)
        out = ctx.register_output("box_gro", "%s_waterbox.gro" % ctx.system.name)
        args = [
            "editconf",
            "-f",
            src,
            "-o",
            out,
            "-d",
            str(ctx.params["box_distance"]),
            "-bt",
            ctx.params["box_type"],
        ]
        if ctx.params["center"]:
            args.append("-c")
        return [("gmx", args, None)]

    def resolve_inputs(self, system, registry=None) -> list:
        return ["complex_gro"] if system.has_ligands else ["processed_gro"]
