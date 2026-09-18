"""Ligand parameterization: obabel -> antechamber -> acpype (or manual).

Splitting is NOT part of this step anymore: embedded ligands come from
``split_complex`` and multi-molecule files from ``split_ligand`` /
``pymol_split_ligand``. This step only receives single-molecule inputs.
"""

from __future__ import annotations

import glob
import os
import re
import shutil

from mdkit import atomnum, mol2, topology
from mdkit.exceptions import ConfigError, StepError
from mdkit.steps.base import Step


DEFAULT_POSRE_LEVELS = {}

_POSRE_DEFINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class LigandPrepStep(Step):
    name = "ligand_prep"
    version = "2.2"
    description = "配体加氢、电荷计算与 GROMACS 拓扑生成（GAFF2/手动）"
    inputs = []
    outputs = []
    param_schema = {
        "ligand_force_field": {"type": str, "default": "gaff2"},
        "charge_method": {"type": str, "default": "bcc"},
        # 配体位置限制等级：define 宏名 -> 力常数 kJ/mol/nm²。
        # 由 workflow 声明（mdp_overrides 里的 -D 宏必须与键一致），
        # 不声明和置空 {} 则完全不生成 posre。
        "posre_levels": {"type": dict, "default": dict(DEFAULT_POSRE_LEVELS)},
    }
    env_requirements = ["obabel", "antechamber", "parmchk2", "acpype"]

    def resolve_inputs_with(self, system, registry) -> list:
        logicals = []
        for ligand in system.ligands:
            if ligand.method == "manual":
                logicals.append("ligand_itp_src:%s" % ligand.name)
                logicals.append("ligand_gro_src:%s" % ligand.name)
                continue
            if registry is not None and registry.get("ligand_mol:%s" % ligand.name):
                logicals.append("ligand_mol:%s" % ligand.name)
            elif registry is not None and registry.get(
                "split_ligand_pdb:%s" % ligand.name
            ):
                logicals.append("split_ligand_pdb:%s" % ligand.name)
            else:
                logicals.append("ligand_sdf:%s" % ligand.name)
        return logicals

    def resolve_inputs(self, system, registry=None) -> list:
        return self.resolve_inputs_with(system, registry)

    def run(self, ctx) -> None:
        system = ctx.system
        if not system.has_ligands:
            ctx.log.info("无配体，跳过配体预处理")
            return
        for ligand in system.ligands:
            if not os.path.isfile(ligand.file):
                raise StepError(
                    "配体 %s 文件不存在: %s" % (ligand.name, ligand.file)
                )
            if ligand.method == "manual":
                self._manual(ctx, ligand)
            else:
                self._auto(ctx, ligand)
            ctx.log.info("配体 %s 预处理完成", ligand.name)

    def _add_posre(self, ctx, ligand, itp_path, gro_path) -> None:
        """生成重原子位置限制（1000/100/10）并注入 itp 条件包含。

        等级由 workflow 参数 ``posre_levels``（define 宏名 -> 力常数）
        决定，mdp 里的 ``-DPOSRES_LIG_*`` 开关激活对应等级；
        生产 MD 不定义任何开关即为自由态。
        注入块放在 itp 末尾（[ position_restraints ] 必须位于键合项之后）。
        """
        levels = self._validated_posre_levels(ctx)
        if not levels:
            return
        heavy = ctx.path("%s_heavy.ndx" % ligand.name)
        ctx.run_gmx(
            ["select", "-s", gro_path, "-on", heavy, "-select", 'not name "H*"']
        )
        specs = []
        for define, fc in levels.items():
            fc_tag = "%g" % fc
            rel = "posre_%s_%s.itp" % (ligand.gmx_name, fc_tag)
            ctx.run_gmx(
                [
                    "genrestr",
                    "-f",
                    gro_path,
                    "-n",
                    heavy,
                    "-o",
                    ctx.path(rel),
                    "-fc",
                    fc_tag,
                    fc_tag,
                    fc_tag,
                ],
                stdin_text="0\n",
            )
            ctx.register_output(
                "ligand_posre_%s:%s" % (fc_tag, ligand.name), rel
            )
            specs.append((define, os.path.join(ctx.step_dir, rel)))
        topology.append_posre_includes(itp_path, specs)
        ctx.remove_temp("%s_heavy.ndx" % ligand.name)

    def _validated_posre_levels(self, ctx) -> dict:
        """校验 workflow 传入的 posre_levels 并返回有序的 {宏名: 力常数}。"""
        levels = dict(ctx.params.get("posre_levels") or {})
        seen_tags = set()
        for define, fc in levels.items():
            if not _POSRE_DEFINE_RE.match(define):
                raise ConfigError(
                    "posre_levels 宏名不合法（需为 C 预处理宏）: %r" % define
                )
            try:
                fc_val = float(fc)
            except (TypeError, ValueError):
                raise ConfigError(
                    "posre_levels %s 的力常数不合法: %r" % (define, fc)
                )
            if fc_val <= 0:
                raise ConfigError(
                    "posre_levels %s 的力常数必须为正: %r" % (define, fc)
                )
            tag = "%g" % fc_val
            if tag in seen_tags:
                raise ConfigError(
                    "posre_levels 力常数重复（posre 文件名冲突）: %s" % fc
                )
            seen_tags.add(tag)
            levels[define] = fc_val
        return levels

    def _manual(self, ctx, ligand) -> None:
        itp = ctx.register_output(
            "ligand_itp:%s" % ligand.name, "%s_GMX.itp" % ligand.name
        )
        gr = ctx.register_output(
            "ligand_gro:%s" % ligand.name, "%s_GMX.gro" % ligand.name
        )
        shutil.copyfile(ligand.itp_file, itp)
        shutil.copyfile(ligand.gro_file, gr)
        topology.rename_molecule(itp, gr, ligand.gmx_name)
        atomnum.fix_file(itp)
        self._add_posre(ctx, ligand, itp, gr)

    def _auto(self, ctx, ligand) -> None:
        src = (
            ctx.registry.get("ligand_mol:%s" % ligand.name)
            or ctx.registry.get("split_ligand_pdb:%s" % ligand.name)
            or ctx.registry.get("ligand_sdf:%s" % ligand.name)
            or ligand.file
        )
        fmt = _fmt_for_src(src, ligand)
        if not os.path.isfile(src):
            raise StepError("配体 %s 的输入文件不存在: %s" % (ligand.name, src))
        sdf_h = ctx.path("%s_H.sdf" % ligand.name)
        mol2_out = ctx.path("%s.mol2" % ligand.name)
        itp = ctx.register_output(
            "ligand_itp:%s" % ligand.name, "%s_GMX.itp" % ligand.name
        )
        gr = ctx.register_output(
            "ligand_gro:%s" % ligand.name, "%s_GMX.gro" % ligand.name
        )
        ctx.run_cmd(
            [
                "obabel",
                "-i",
                fmt,
                src,
                "-o",
                "sdf",
                "-O",
                sdf_h,
                "-h",
            ]
        )
        ctx.run_cmd(
            [
                "antechamber",
                "-i",
                sdf_h,
                "-fi",
                "sdf",
                "-o",
                mol2_out,
                "-fo",
                "mol2",
                "-at",
                ctx.params["ligand_force_field"],
                "-c",
                ctx.params["charge_method"],
                "-s",
                "2",
            "-nc",
            str(int(ligand.charge)),
        ]
        )
        mol2.rename_molecule_name(mol2_out, ligand.gmx_name)
        ctx.run_cmd(["acpype", "-i", mol2_out])
        candidates = sorted(glob.glob(ctx.path("%s*.acpype" % ligand.gmx_name)))
        if not candidates:
            raise StepError(
                "acpype 未生成 %s.acpype 目录（%s）。"
                "请检查 acpype 输出路径中的文件，确定 <配体名>_GMX.itp 的真实"
                "“配体名”（实际目录: %s）"
                % (
                    ligand.gmx_name,
                    ctx.cwd,
                    _acpype_dir_summary(ctx.cwd),
                )
            )
        acpype_dir = candidates[0]
        src_itp = os.path.join(acpype_dir, "%s_GMX.itp" % ligand.gmx_name)
        src_gro = os.path.join(acpype_dir, "%s_GMX.gro" % ligand.gmx_name)
        if not os.path.isfile(src_itp) or not os.path.isfile(src_gro):
            raise StepError(
                "acpype 输出缺少 %s_GMX.itp/gro（目录: %s）。"
                "请检查 acpype 输出路径中的文件，确定 <配体名>_GMX.itp 的真实"
                "“配体名”（实际文件: %s）"
                % (
                    ligand.gmx_name,
                    acpype_dir,
                    _acpype_dir_summary(acpype_dir),
                )
            )
        shutil.copyfile(src_itp, itp)
        shutil.copyfile(src_gro, gr)
        topology.rename_molecule(itp, gr, ligand.gmx_name)
        atomnum.fix_file(itp)
        self._add_posre(ctx, ligand, itp, gr)
        ctx.remove_temp("%s.acpype" % ligand.gmx_name)
        ctx.remove_temp("%s_H.sdf" % ligand.name)
        ctx.remove_temp("%s.mol2" % ligand.name)

    def build_commands(self, ctx):
        """Preview of the ligand toolchain (no files are created)."""
        cmds = []
        for ligand in ctx.system.ligands:
            if ligand.method == "manual":
                continue
            src = (
                ctx.registry.get("ligand_mol:%s" % ligand.name)
                or ctx.registry.get("split_ligand_pdb:%s" % ligand.name)
                or ctx.registry.get("ligand_sdf:%s" % ligand.name)
                or ligand.file
            )
            fmt = _fmt_for_src(src, ligand)
            sdf_h = ctx.path("%s_H.sdf" % ligand.name)
            mol2_out = ctx.path("%s.mol2" % ligand.name)
            cmds.append(
                ("cmd", ["obabel", "-i", fmt, src, "-o", "sdf", "-O", sdf_h, "-h"], None)
            )
            cmds.append(
                (
                    "cmd",
                    [
                        "antechamber",
                        "-i",
                        sdf_h,
                        "-fi",
                        "sdf",
                        "-o",
                        mol2_out,
                        "-fo",
                        "mol2",
                        "-at",
                        ctx.params["ligand_force_field"],
                        "-c",
                        ctx.params["charge_method"],
                        "-s",
                        "2",
                        "-nc",
                        str(int(ligand.charge)),
                    ],
                    None,
                )
            )
            cmds.append(("cmd", ["acpype", "-i", mol2_out], None))
            levels = self._validated_posre_levels(ctx)
            if levels:
                heavy = ctx.path("%s_heavy.ndx" % ligand.name)
                lig_gro = ctx.path("%s_GMX.gro" % ligand.name)
                cmds.append(
                    (
                        "gmx",
                        [
                            "select",
                            "-s",
                            lig_gro,
                            "-on",
                            heavy,
                            "-select",
                            'not name "H*"',
                        ],
                        None,
                    )
                )
                for define, fc in levels.items():
                    fc_tag = "%g" % fc
                    cmds.append(
                        (
                            "gmx",
                            [
                                "genrestr",
                                "-f",
                                lig_gro,
                                "-n",
                                heavy,
                                "-o",
                                ctx.path(
                                    "posre_%s_%s.itp"
                                    % (ligand.gmx_name, fc_tag)
                                ),
                                "-fc",
                                fc_tag,
                                fc_tag,
                                fc_tag,
                            ],
                            "0\n",
                        )
                    )
        return cmds


def _fmt_for_src(src: str, ligand) -> str:
    ext = os.path.splitext(src)[1].lower()
    if ext == ".mol2":
        return "mol2"
    if ext in (".sdf", ".sd"):
        return "sdf"
    if ext == ".pdb":
        return "pdb"
    return ligand.resolved_format()


def _acpype_dir_summary(directory: str) -> str:
    parts = []
    itps = sorted(glob.glob(os.path.join(directory, "*_GMX.itp")))
    parts.extend(os.path.basename(p) for p in itps)
    for d in sorted(glob.glob(os.path.join(directory, "*.acpype"))):
        inner = sorted(glob.glob(os.path.join(d, "*_GMX.itp")))
        if inner:
            parts.extend(
                os.path.join(os.path.basename(d), os.path.basename(p))
                for p in inner
            )
        else:
            parts.append(os.path.basename(d) + "/")
    return "、".join(parts) or "（目录为空）"
