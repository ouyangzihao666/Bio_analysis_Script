"""Merge protein + ligands into one structure and topology.

Topology side: each unique GROMACS molecule (``gmx_name``) is included via
its own ``<name>_GMX.itp`` file (one include per group; ``[ atomtypes ]``
is kept only in the first include and stripped from the rest, with atom
types introduced by later groups merged into the first itp). Structure
side: every extracted ligand copy is concatenated in order — no dedup, so
the total atom count always matches the ``[ molecules ]`` counts.
"""

from __future__ import annotations

import os

from mdkit import gro, topology
from mdkit.steps.base import Step


class ComplexMergeStep(Step):
    name = "complex_merge"
    version = "26.0919.1"
    description = "蛋白-配体结构与拓扑合并（同名配体按 count 合并）"
    inputs = ["processed_gro", "topol_top"]
    outputs = [
        ("complex_gro", "{system}_complex.gro", False),
        ("complex_top", "{system}_complex.top", False),
    ]
    param_schema = {}

    def run(self, ctx) -> None:
        system = ctx.system
        if not system.has_ligands:
            ctx.log.info("无配体，complex_merge 跳过（结构/拓扑沿用蛋白预处理结果）")
            return
        info = self.execute(ctx)
        ctx.log.info(
            "结构合并完成: %d 原子（蛋白 %d + 配体 %d）",
            info["natoms"],
            info["protein_atoms"],
            sum(info["ligand_atom_counts"]),
        )
        ctx.log.info("拓扑合并完成: %s", ctx.output_path("complex_top"))

    def actions(self, ctx):
        """结构合并与拓扑合并都是纯 Python，走模块级函数（脚本可复用）。"""
        system = ctx.system
        if not system.has_ligands:
            return []
        paths = self.get_input_paths(ctx)
        protein_gro = paths["processed_gro"]
        protein_top = paths["topol_top"]
        ligand_gros = [
            ctx.registry.require("ligand_gro:%s" % ligand.name, self.name)
            for ligand in system.ligands
        ]
        complex_gro = ctx.register_output(
            "complex_gro", "%s_complex.gro" % system.name
        )
        complex_top = ctx.register_output(
            "complex_top", "%s_complex.top" % system.name
        )
        groups = []
        for group in _group_by_gmx_name(system.ligands):
            rep = group[0]
            rel = "%s_GMX.itp" % rep.name
            ctx.register_output("ligand_itp_copy:%s" % rep.name, rel)
            groups.append(
                {
                    "gmx_name": rep.gmx_name,
                    "rep": rep.name,
                    "itp_src": ctx.registry.require(
                        "ligand_itp:%s" % rep.name, self.name
                    ),
                    "count": len(group),
                }
            )
        return [
            (
                "py",
                merge_structure,
                (protein_gro, ligand_gros, complex_gro, system.name),
                {},
            ),
            (
                "py",
                merge_topology,
                (protein_top, complex_top, ctx.step_dir, ctx.cwd, groups),
                {},
            ),
        ]

    def get_input_paths(self, ctx):
        return {
            "processed_gro": ctx.get_input("processed_gro"),
            "topol_top": ctx.get_input("topol_top"),
        }

    def _resolve_inputs(self, system, registry) -> list:
        logicals = list(self.inputs)
        for ligand in system.ligands:
            logicals.append("ligand_gro:%s" % ligand.name)
            logicals.append("ligand_itp:%s" % ligand.name)
        return logicals

    def resolve_inputs(self, system, registry=None) -> list:
        return self._resolve_inputs(system, registry)


def _group_by_gmx_name(ligands):
    """Group ligands by gmx_name, preserving first-occurrence order."""
    groups = []
    index = {}
    for ligand in ligands:
        if ligand.gmx_name not in index:
            index[ligand.gmx_name] = len(groups)
            groups.append([ligand])
        else:
            groups[index[ligand.gmx_name]].append(ligand)
    return groups


def merge_structure(protein_gro, ligand_gros, out_gro, title) -> dict:
    """蛋白 + 各配体结构拼接为复合物 gro（模块级：脚本可直接调用）。"""
    return gro.merge_gro(protein_gro, list(ligand_gros), out_gro, title)


def merge_topology(protein_top, out_top, step_dir, stage_dir, groups) -> None:
    """生成复合物拓扑：itp 副本 + include + [ molecules ]。

    ``groups`` 的每一项为 ``{gmx_name, rep, itp_src, count}``。每个 itp 只在
    第一个里保留 ``[ atomtypes ]``（GROMACS 只允许一个），后续 itp 引入的
    原子类型合并进第一个，include 指向提交后的步骤目录。
    """
    topology.absolutize_includes(protein_top, out_top)
    kept_types = {}
    include_paths = []
    first_itp = None
    first_types = None
    for group in groups:
        rel = "%s_GMX.itp" % group["rep"]
        stage_itp = os.path.join(stage_dir, rel)
        topology.prepare_ligand_itp(group["itp_src"], stage_itp, kept_types)
        if first_itp is None:
            first_itp = stage_itp
            first_types = set(kept_types)
        include_paths.append(os.path.join(step_dir, rel))
    if first_itp is not None and first_types is not None:
        extra = {
            name: line
            for name, line in kept_types.items()
            if name not in first_types
        }
        if extra:
            topology.append_atomtypes(first_itp, extra)
    topology.insert_includes_after_first(out_top, include_paths)
    topology.append_molecules(
        out_top, [(group["gmx_name"], group["count"]) for group in groups]
    )
