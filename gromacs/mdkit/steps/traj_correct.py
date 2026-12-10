"""Trajectory PBC correction (whole -> nojump -> center/pbc)."""

from __future__ import annotations

import os

from mdkit.exceptions import StepError
from mdkit.steps.base import Step


class TrajCorrectStep(Step):
    name = "traj_correct"
    version = "26.0919.1"
    description = "轨迹周期性校正：whole → nojump → center + pbc + compact"
    passthrough_extra_args = True
    inputs = ["md_tpr", "md_gro", "index_ndx"]
    outputs = [
        ("corrected_xtc", "{system}_md_corrected.xtc", False),
        ("corrected_gro", "{system}_md_corrected.gro", False),
    ]
    param_schema = {
        "method": {
            "type": str,
            "default": "pbc_mol",
            "choices": ["pbc_none", "pbc_nojump", "pbc_mol", "pbc_atom", "pbc_res"],
        },
        "whole_group": {"type": str, "default": "System"},
        "center_group": {"type": str, "default": "Protein"},
        "output_group": {"type": str, "default": "System"},
        "extra_args": {"type": str, "default": ""},
    }
    env_requirements = ["gmx"]

    def run(self, ctx) -> None:
        self.execute(ctx)
        ctx.log.info("轨迹校正完成（%s）", ctx.params["method"])

    def actions(self, ctx):
        """pbc_none 只做文件复制；其余先跑 trjconv，再收尾搬移/清理。"""
        gro_in = ctx.get_input("md_gro")
        system = ctx.system.name
        method = ctx.params["method"]
        xtc = ctx.registry.get("md_xtc")
        if not xtc or (not ctx.dry_run and not os.path.isfile(xtc)):
            if ctx.dry_run:
                # plan：上游还没产出轨迹，本步骤先不展示（避免列出无法执行的搬移）
                return []
            raise StepError("未找到生产轨迹 md_xtc，无法执行轨迹校正")
        corrected_xtc = ctx.register_output(
            "corrected_xtc", "%s_md_corrected.xtc" % system
        )
        corrected_gro = ctx.register_output(
            "corrected_gro", "%s_md_corrected.gro" % system
        )
        if method == "pbc_none":
            return [
                ("py", copy_file, (xtc, corrected_xtc), {}),
                ("py", copy_file, (gro_in, corrected_gro), {}),
            ]

        actions = list(super().actions(ctx))
        nojump = ctx.path("%s_temp_nojump.xtc" % system)
        if method == "pbc_nojump":
            actions.append(("py", move_file, (nojump, corrected_xtc), {}))
            actions.append(("py", copy_file, (gro_in, corrected_gro), {}))
        temps = [
            ctx.path("%s_temp_whole.xtc" % system),
            ctx.path("%s_first_frame.gro" % system),
            nojump,
        ]
        actions.append(("py", remove_files, (temps,), {}))
        return actions

    def build_commands(self, ctx):
        tpr = ctx.get_input("md_tpr")
        gro_in = ctx.get_input("md_gro")
        ndx = ctx.get_input("index_ndx")
        xtc = ctx.registry.get("md_xtc")
        if not xtc or (not ctx.dry_run and not os.path.isfile(xtc)):
            return []
        system = ctx.system.name
        method = ctx.params["method"]
        corrected_xtc = ctx.register_output(
            "corrected_xtc", "%s_md_corrected.xtc" % system
        )
        corrected_gro = ctx.register_output(
            "corrected_gro", "%s_md_corrected.gro" % system
        )
        if method == "pbc_none":
            return []
        whole = ctx.path("%s_temp_whole.xtc" % system)
        first = ctx.path("%s_first_frame.gro" % system)
        nojump = ctx.path("%s_temp_nojump.xtc" % system)
        whole_g = ctx.params["whole_group"]
        cmds = [
            ("gmx", ["trjconv", "-f", xtc, "-s", tpr, "-o", whole, "-pbc", "whole", "-n", ndx], "%s\n" % whole_g),
            ("gmx", ["trjconv", "-f", whole, "-s", tpr, "-dump", "0", "-o", first, "-n", ndx], "%s\n" % whole_g),
            ("gmx", ["trjconv", "-f", whole, "-s", first, "-o", nojump, "-pbc", "nojump", "-n", ndx], "%s\n" % whole_g),
        ]

        if method in ("pbc_mol", "pbc_atom", "pbc_res"):
            pbc_arg = method.split("_")[1]
            center = ctx.params["center_group"]
            output = ctx.params["output_group"]
            selection = "%s\n%s\n" % (center, output)
            cmds.append(
                ("gmx", ["trjconv", "-f", nojump, "-s", tpr, "-o", corrected_xtc, "-center", "-pbc", pbc_arg, "-ur", "compact", "-n", ndx], selection)
            )
            cmds.append(
                ("gmx", ["trjconv", "-f", gro_in, "-s", tpr, "-o", corrected_gro, "-center", "-pbc", pbc_arg, "-ur", "compact", "-n", ndx], selection)
            )
        return cmds


def copy_file(src: str, dst: str) -> None:
    """逐字节复制（模块级：脚本可直接调用）。"""
    with open(src, "rb") as fh_in, open(dst, "wb") as fh_out:
        fh_out.write(fh_in.read())


def move_file(src: str, dst: str) -> None:
    os.replace(src, dst)


def remove_files(paths) -> None:
    for path in paths:
        if os.path.isfile(path):
            os.remove(path)
