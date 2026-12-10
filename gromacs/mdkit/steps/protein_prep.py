"""Protein preparation: multimer merge, water removal, pdb2gmx."""

from __future__ import annotations

import os
import glob

from mdkit import gro
from mdkit.steps.base import Step


class ProteinPrepStep(Step):
    name = "protein_prep"
    version = "26.0919.1"
    description = "pdb2gmx 生成蛋白结构与拓扑（支持多链多聚体合并）"
    inputs = []
    outputs = [
        ("processed_gro", "{system}_processed.gro", False),
        ("topol_top", "{system}_topol.top", False),
        ("posre_itp", "posre.itp", True),
    ]
    param_schema = {
        "force_field": {"type": str, "default": "amber99sb-ildn"},
        "water_model": {"type": str, "default": "tip3p"},
        "ignh": {"type": bool, "default": True},
        "remove_water": {"type": bool, "default": True},
        "ph": {"type": float, "default": None},
        "chainsep": {"type": str, "default": ""},
    }
    env_requirements = ["gmx"]

    def resolve_inputs(self, system, registry=None) -> list:
        if registry is not None and registry.get("split_protein_pdb"):
            return ["split_protein_pdb"]
        logicals = ["protein_pdb"]
        logicals += [
            "protein_chain:%d" % i for i in range(len(system.protein.chains))
        ]
        return logicals

    def run(self, ctx) -> None:
        if ctx.params.get("ph") is not None:
            ctx.log.warning(
                "pH=%.1f 为预留参数：当前版本不执行质子化调整，请自行预处理结构",
                ctx.params["ph"],
            )
        self.execute(ctx)
        # posre.itp 与 .ff 目录是 pdb2gmx 的可选产物，按实际产出登记输出。
        if os.path.isfile(ctx.path("posre.itp")):
            ctx.register_output("posre_itp", "posre.itp")
        for ff_dir in sorted(glob.glob(ctx.path("*.ff"))):
            name = os.path.basename(ff_dir.rstrip(os.sep))
            if os.path.isdir(ff_dir):
                ctx.register_output("ff_dir_%s" % name, name)
        ctx.log.info(
            "蛋白预处理完成: %s",
            ctx.path("%s_processed.gro" % ctx.system.name),
        )

    def actions(self, ctx):
        """先备好 pdb2gmx 的输入结构（拆分产物 / 多链合并 / 去水），再跑命令。"""
        actions = []
        if not ctx.registry.get("split_protein_pdb"):
            chains = list(ctx.system.protein.chains)
            if len(chains) > 1:
                actions.append(
                    (
                        "py",
                        merge_pdb_chains,
                        (
                            chains,
                            ctx.path("%s_merged.pdb" % ctx.system.name),
                            ctx.params["remove_water"],
                        ),
                        {},
                    )
                )
            elif ctx.params["remove_water"]:
                actions.append(
                    (
                        "py",
                        strip_pdb,
                        (
                            chains[0],
                            ctx.path("%s_clean.pdb" % ctx.system.name),
                            [],
                        ),
                        {},
                    )
                )
        return actions + [tuple(item) for item in super().actions(ctx)]

    def build_commands(self, ctx):
        system = ctx.system
        source = source_pdb_path(ctx)
        processed = ctx.register_output(
            "processed_gro", "%s_processed.gro" % system.name
        )
        topol = ctx.register_output("topol_top", "%s_topol.top" % system.name)
        args = [
            "pdb2gmx",
            "-f",
            source,
            "-o",
            processed,
            "-p",
            topol,
            "-water",
            ctx.params["water_model"],
            "-ff",
            ctx.params["force_field"],
        ]
        if ctx.params["ignh"]:
            args.append("-ignh")
        if ctx.params.get("chainsep"):
            args += ["-chainsep", ctx.params["chainsep"]]
        return [("gmx", args, "0\n")]


def source_pdb_path(ctx) -> str:
    """pdb2gmx 的输入结构：拆分产物 > 多链合并 > 单链（可选去水）。

    纯路径计算，run/build_commands/actions 共用，保证 plan 展示的
    ``-f`` 与真实执行一致。
    """
    split_protein = ctx.registry.get("split_protein_pdb")
    if split_protein:
        return split_protein
    chains = list(ctx.system.protein.chains)
    if len(chains) > 1:
        return ctx.path("%s_merged.pdb" % ctx.system.name)
    if ctx.params["remove_water"]:
        return ctx.path("%s_clean.pdb" % ctx.system.name)
    return chains[0]


def merge_pdb_chains(chains, out_path, remove_water) -> None:
    gro.merge_pdb_chains(list(chains), out_path, remove_water=remove_water)


def strip_pdb(src: str, dst: str, extra_resnames) -> None:
    extra = {r.upper() for r in extra_resnames}
    with open(src, "r", encoding="utf-8", errors="replace") as fh_in, open(
        dst, "w", encoding="utf-8"
    ) as fh_out:
        for line in fh_in:
            if line.startswith(("ATOM", "HETATM")):
                resname = line[17:20].strip().upper()
                if resname in gro.WATER_RES or resname in extra:
                    continue
            fh_out.write(line)
