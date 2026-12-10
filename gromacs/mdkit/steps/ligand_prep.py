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
    version = "26.1126.1"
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
        if not ctx.system.has_ligands:
            ctx.log.info("无配体，跳过配体预处理")
            return
        for ligand in ctx.system.ligands:
            if not os.path.isfile(ligand.file):
                raise StepError(
                    "配体 %s 文件不存在: %s" % (ligand.name, ligand.file)
                )
        self.execute(ctx)
        for ligand in ctx.system.ligands:
            ctx.log.info("配体 %s 预处理完成", ligand.name)

    def actions(self, ctx):
        """每个配体的外部命令与纯 Python 处理按真实顺序交错。

        antechamber 之后必须先改写 mol2 里的分子名（acpype 用它命名输出
        目录与 itp），所以纯 Python 处理不能整体挪到命令之后。所有 Python
        处理都是模块级函数，``run()`` 与 ``mdkit plan`` 生成的脚本执行
        同一份实现。
        """
        if not ctx.system.has_ligands:
            return []
        actions = []
        for ligand in ctx.system.ligands:
            actions.extend(self._ligand_actions(ctx, ligand))
        return actions

    def _ligand_actions(self, ctx, ligand):
        itp = ctx.register_output(
            "ligand_itp:%s" % ligand.name, "%s_GMX.itp" % ligand.name
        )
        gr = ctx.register_output(
            "ligand_gro:%s" % ligand.name, "%s_GMX.gro" % ligand.name
        )
        if ligand.method == "manual":
            actions = [
                (
                    "py",
                    prepare_manual_ligand,
                    (ligand.itp_file, ligand.gro_file, itp, gr, ligand.gmx_name),
                    {},
                )
            ]
        else:
            src = (
                ctx.registry.get("ligand_mol:%s" % ligand.name)
                or ctx.registry.get("split_ligand_pdb:%s" % ligand.name)
                or ctx.registry.get("ligand_sdf:%s" % ligand.name)
                or ligand.file
            )
            sdf_h = ctx.path("%s_H.sdf" % ligand.name)
            mol2_out = ctx.path("%s.mol2" % ligand.name)
            actions = [
                (
                    "cmd",
                    [
                        "obabel",
                        "-i",
                        _fmt_for_src(src, ligand),
                        src,
                        "-o",
                        "sdf",
                        "-O",
                        sdf_h,
                        "-h",
                    ],
                    None,
                    None,
                ),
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
                    None,
                ),
                # acpype 用 mol2 内的分子名命名输出，必须先改写。
                ("py", mol2.rename_molecule_name, (mol2_out, ligand.gmx_name), {}),
                ("cmd", ["acpype", "-i", mol2_out], None, None),
                (
                    "py",
                    prepare_auto_ligand,
                    (ligand.gmx_name, ligand.name, ctx.cwd, itp, gr),
                    {},
                ),
            ]
        actions.extend(self._posre_actions(ctx, ligand, gr, itp))
        return actions

    def _posre_actions(self, ctx, ligand, gr, itp):
        """位置限制：gmx select/genrestr 生成 itp，再把条件包含注入配体 itp。"""
        levels = self._validated_posre_levels(ctx)
        if not levels:
            return []
        heavy = ctx.path("%s_heavy.ndx" % ligand.name)
        actions = [
            (
                "gmx",
                ["select", "-s", gr, "-on", heavy, "-select", 'not name "H*"'],
                None,
                None,
            )
        ]
        specs = []
        for define, fc in levels.items():
            fc_tag = "%g" % fc
            rel = "posre_%s_%s.itp" % (ligand.gmx_name, fc_tag)
            out = ctx.register_output(
                "ligand_posre_%s:%s" % (fc_tag, ligand.name), rel
            )
            actions.append(
                (
                    "gmx",
                    [
                        "genrestr",
                        "-f",
                        gr,
                        "-n",
                        heavy,
                        "-o",
                        out,
                        "-fc",
                        fc_tag,
                        fc_tag,
                        fc_tag,
                    ],
                    "0\n",
                    None,
                )
            )
            specs.append((define, os.path.join(ctx.step_dir, rel)))
        actions.append(("py", topology.append_posre_includes, (itp, specs), {}))
        actions.append(("py", remove_files, ([heavy],), {}))
        return actions

    def build_commands(self, ctx):
        """外部命令取自 ``actions``，preview 与真实执行共用同一份定义。

        ``gmx select`` / ``gmx genrestr`` 与 obabel/acpype 一样是外部命令，
        只是 kind 为 "gmx"（由 runner 解析成 ``gmx <子命令>``），两者都要返回。
        """
        return [
            (a[0], a[1], a[2], a[3])
            for a in self.actions(ctx)
            if a[0] in ("cmd", "gmx")
        ]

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


def prepare_manual_ligand(itp_src, gro_src, itp_dst, gro_dst, gmx_name) -> None:
    """手动配体：复制 itp/gro，统一分子名并补原子序数。"""
    shutil.copyfile(itp_src, itp_dst)
    shutil.copyfile(gro_src, gro_dst)
    topology.rename_molecule(itp_dst, gro_dst, gmx_name)
    atomnum.fix_file(itp_dst)


def prepare_auto_ligand(gmx_name, ligand_name, workdir, itp_dst, gro_dst) -> None:
    """自动配体：从 acpype 产物取出 itp/gro，统一分子名并补原子序数。"""
    candidates = sorted(glob.glob(os.path.join(workdir, "%s*.acpype" % gmx_name)))
    if not candidates:
        raise StepError(
            "acpype 未生成 %s.acpype 目录（%s）。"
            "请检查 acpype 输出路径中的文件，确定 <配体名>_GMX.itp 的真实"
            "“配体名”（实际目录: %s）"
            % (gmx_name, workdir, _acpype_dir_summary(workdir))
        )
    acpype_dir = candidates[0]
    src_itp = os.path.join(acpype_dir, "%s_GMX.itp" % gmx_name)
    src_gro = os.path.join(acpype_dir, "%s_GMX.gro" % gmx_name)
    if not os.path.isfile(src_itp) or not os.path.isfile(src_gro):
        raise StepError(
            "acpype 输出缺少 %s_GMX.itp/gro（目录: %s）。"
            "请检查 acpype 输出路径中的文件，确定 <配体名>_GMX.itp 的真实"
            "“配体名”（实际文件: %s）"
            % (gmx_name, acpype_dir, _acpype_dir_summary(acpype_dir))
        )
    shutil.copyfile(src_itp, itp_dst)
    shutil.copyfile(src_gro, gro_dst)
    topology.rename_molecule(itp_dst, gro_dst, gmx_name)
    atomnum.fix_file(itp_dst)
    shutil.rmtree(acpype_dir, ignore_errors=True)
    remove_files(
        [
            os.path.join(workdir, "%s_H.sdf" % ligand_name),
            os.path.join(workdir, "%s.mol2" % ligand_name),
        ]
    )


def remove_files(paths) -> None:
    for path in paths:
        if os.path.isfile(path):
            os.remove(path)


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
