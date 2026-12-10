"""Generate a custom index with protein / ligand / water / ion groups."""

from __future__ import annotations

from mdkit import gro
from mdkit.exceptions import StepError
from mdkit.steps.base import Step


def build_index(structure_gro, protein_gro, ligand_gros, ligand_names, out, ion_names):
    """按蛋白/各配体原子数生成索引组（模块级：脚本可直接调用）。"""
    protein_atoms = gro.read_gro(protein_gro)["natoms"]
    ligand_counts = [gro.read_gro(p)["natoms"] for p in ligand_gros]
    return gro.build_index(
        structure_gro,
        protein_atoms,
        ligand_counts,
        ligand_names,
        out,
        ion_names,
    )


class IndexStep(Step):
    name = "index"
    version = "26.0919.1"
    description = "生成自定义索引（每配体独立组，供校正与分析使用）"
    # 透传步骤：当前实现是纯 Python 生成索引，没有 gmx 命令，
    # extra_args 被接受但暂无可附加的命令；若后续引入 make_ndx 会自动透传。
    passthrough_extra_args = True
    inputs = ["ions_gro", "processed_gro"]
    outputs = [("index_ndx", "{system}.ndx", False)]
    param_schema = {"extra_args": {"type": str, "default": ""}}

    def _ion_names(self, ctx):
        ions = ctx.step_params("ions")
        if ions is None:
            raise StepError(
                "index 步骤需要工作流中的 ions 步骤提供阴阳离子名称"
                "（positive_ion/negative_ion），但未找到 ions 步骤"
            )
        pos = ions.get("positive_ion")
        neg = ions.get("negative_ion")
        if not pos or not neg:
            raise StepError(
                "生成 Ion 索引组需要显式配置 positive_ion/negative_ion，"
                "未提供默认值"
            )
        return (pos, neg)

    def run(self, ctx) -> None:
        self.execute(ctx)
        ctx.log.info("索引生成完成: %s", ctx.output_path("index_ndx"))

    def actions(self, ctx):
        structure = ctx.get_input("ions_gro")
        protein_gro = ctx.get_input("processed_gro")
        ligand_gros = []
        if ctx.system.has_ligands:
            # complex_gro 只用于校验原子数（旧实现读后未使用），保留读取。
            ctx.get_input("complex_gro")
            for ligand in ctx.system.ligands:
                ligand_gros.append(
                    ctx.registry.require("ligand_gro:%s" % ligand.name, self.name)
                )
        out = ctx.register_output("index_ndx", "%s.ndx" % ctx.system.name)
        return [
            (
                "py",
                build_index,
                (
                    structure,
                    protein_gro,
                    ligand_gros,
                    [lig.name for lig in ctx.system.ligands],
                    out,
                    self._ion_names(ctx),
                ),
                {},
            )
        ]

    def resolve_inputs(self, system, registry=None) -> list:
        logicals = list(self.inputs)
        if system.has_ligands:
            logicals.append("complex_gro")
        for ligand in system.ligands:
            logicals.append("ligand_gro:%s" % ligand.name)
        return logicals
