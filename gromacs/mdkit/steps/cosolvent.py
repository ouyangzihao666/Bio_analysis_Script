"""Insert cosolvent molecules before the water solvation step."""

from __future__ import annotations

import os

from mdkit import __version__, doctor, gro, topology
from mdkit.exceptions import ConfigError, StepError
from mdkit.io import atomic_write_json
from mdkit.steps.base import Step


def resolve_cosolvent_count(params: dict, box_volume_nm3: float) -> dict:
    nmol = int(params.get("nmol") or 0)
    molarity = float(params.get("molarity") or 0.0)
    fraction = float(params.get("volume_fraction") or 0.0)
    density = float(params.get("density") or 0.0)
    mw = float(params.get("mw") or 0.0)
    if nmol > 0:
        mode = "nmol"
        count = nmol
    elif molarity > 0:
        mode = "molarity"
        count = int(round(0.6022 * molarity * box_volume_nm3))
    elif fraction > 0:
        if density <= 0 or mw <= 0:
            raise ConfigError(
                "volume_fraction 模式需要正的 density 和 mw"
            )
        mode = "volume_fraction"
        molarity = 1000.0 * fraction * density / mw
        count = int(round(0.6022 * molarity * box_volume_nm3))
    else:
        raise ConfigError(
            "cosolvent 需要 nmol、molarity、volume_fraction 之一大于 0"
        )
    if count < 1:
        raise ConfigError(
            "cosolvent 计算得到的分子数为 %d；请检查盒子体积或浓度" % count
        )
    if count > 100000:
        raise ConfigError(
            "cosolvent 计算得到的分子数 %d 超过上限 100000" % count
        )
    nominal_molarity = count / (0.6022 * box_volume_nm3)
    nominal_fraction = None
    if density > 0 and mw > 0:
        nominal_fraction = nominal_molarity * mw / (1000.0 * density)
    return {
        "mode": mode,
        "nmol": count,
        "nominal_molarity": nominal_molarity,
        "nominal_volume_fraction": nominal_fraction,
    }


def prepare_cosolvent_topology(
    src_top, dst_top, src_itp, dst_itp, include_itp, name, count
):
    return topology.prepare_cosolvent_topology(
        src_top, dst_top, src_itp, dst_itp, include_itp, name, count
    )


def write_cosolvent_report(
    report_path,
    box_gro,
    mixed_gro,
    unit_gro,
    molecule,
    mode,
    nmol_requested,
    nominal_molarity,
    nominal_volume_fraction,
    seed,
    tries,
    charge,
):
    box_atoms = gro.read_gro(box_gro)["natoms"]
    mixed = gro.read_gro(mixed_gro)
    unit_atoms = gro.read_gro(unit_gro)["natoms"]
    if unit_atoms <= 0:
        raise StepError("共溶剂 GRO 原子数为 0: %s" % unit_gro)
    delta = mixed["natoms"] - box_atoms
    if delta < 0 or delta % unit_atoms:
        raise StepError(
            "共溶剂输出原子数异常: 输入 %d，输出 %d，单分子 %d"
            % (box_atoms, mixed["natoms"], unit_atoms)
        )
    inserted = delta // unit_atoms
    if inserted != nmol_requested:
        raise StepError(
            "共溶剂未全部插入: 请求 %d，实际 %d；请增大 tries、扩大盒子或降低浓度"
            % (nmol_requested, inserted)
        )
    volume = gro.box_volume_nm3(mixed["box"])
    report = {
        "mdkit_version": __version__,
        "molecule": molecule,
        "mode": mode,
        "nmol_requested": nmol_requested,
        "nmol_inserted": inserted,
        "box_volume_nm3": round(volume, 6),
        "nominal_molarity": round(nominal_molarity, 6),
        "nominal_volume_fraction": (
            round(nominal_volume_fraction, 6)
            if nominal_volume_fraction is not None
            else None
        ),
        "seed": seed,
        "tries": tries,
        "charge_per_molecule": charge,
        "total_charge": charge * inserted,
        "gmx_version": doctor.gmx_version(),
    }
    atomic_write_json(report_path, report, prefix=".cosolvent_report_")
    return report


class CosolventStep(Step):
    name = "cosolvent"
    version = "26.1210.1"
    description = "在盒子中按目标浓度插入共溶剂分子（须在 solvate 之前）"
    passthrough_extra_args = True
    inputs = ["box_gro"]
    outputs = [
        ("mixed_gro", "{system}_mixed.gro", False),
        ("mixed_top", "{system}_mixed.top", False),
        ("cosolvent_report", "{system}_cosolvent.json", False),
    ]
    param_schema = {
        "itp": {"type": str},
        "gro": {"type": str},
        "name": {"type": str},
        "molarity": {"type": float, "default": 0.0},
        "volume_fraction": {"type": float, "default": 0.0},
        "nmol": {"type": int, "default": 0},
        "density": {"type": float, "default": 0.0},
        "mw": {"type": float, "default": 0.0},
        "seed": {"type": int, "default": 1},
        "tries": {"type": int, "default": 300},
        "radius": {"type": float, "default": 0.0},
        "charge": {"type": float, "default": 0.0},
        "extra_args": {"type": str, "default": ""},
    }
    env_requirements = ["gmx"]

    def validate_params(self, params: dict) -> dict:
        merged = super().validate_params(params)
        merged["name"] = merged["name"].strip()
        if not 1 <= len(merged["name"]) <= 5:
            raise ConfigError("cosolvent name 必须是 1-5 个字符")
        if merged["nmol"] < 0 or merged["molarity"] < 0:
            raise ConfigError("cosolvent nmol/molarity 不能为负数")
        if merged["density"] < 0 or merged["mw"] < 0:
            raise ConfigError("cosolvent density/mw 不能为负数")
        if merged["tries"] <= 0:
            raise ConfigError("cosolvent tries 必须大于 0")
        if merged["radius"] < 0:
            raise ConfigError("cosolvent radius 不能为负数")
        if merged["volume_fraction"] < 0 or merged["volume_fraction"] > 0.6:
            raise ConfigError("cosolvent volume_fraction 必须在 0-0.6 之间")
        if (
            merged["nmol"] <= 0
            and merged["molarity"] <= 0
            and merged["volume_fraction"] <= 0
        ):
            raise ConfigError(
                "cosolvent 需要 nmol、molarity、volume_fraction 之一"
            )
        return merged

    def run(self, ctx) -> None:
        self.execute(ctx)

    def _top_input(self, ctx) -> str:
        if ctx.registry.get("posre_top"):
            return ctx.get_input("posre_top")
        if ctx.system.has_ligands:
            return ctx.get_input("complex_top")
        return ctx.get_input("topol_top")

    def _resolved_paths(self, ctx):
        base = ctx.workflow.base_dir if ctx.workflow is not None else os.getcwd()

        def resolve(value):
            value = os.path.expanduser(str(value))
            if not os.path.isabs(value):
                value = os.path.join(base, value)
            return os.path.abspath(value)

        itp = resolve(ctx.params["itp"])
        unit_gro = resolve(ctx.params["gro"])
        if not os.path.isfile(itp):
            raise StepError("共溶剂 ITP 不存在: %s" % itp)
        if not os.path.isfile(unit_gro):
            raise StepError("共溶剂 GRO 不存在: %s" % unit_gro)
        return itp, unit_gro

    def _count_info(self, ctx, box_gro):
        volume = gro.read_box_volume_nm3(box_gro)
        info = resolve_cosolvent_count(ctx.params, volume)
        info["box_volume_nm3"] = volume
        return info

    def actions(self, ctx):
        box = ctx.get_input("box_gro")
        source_top = self._top_input(ctx)
        itp, unit_gro = self._resolved_paths(ctx)
        info = self._count_info(ctx, box)
        mixed_gro = ctx.register_output(
            "mixed_gro", "%s_mixed.gro" % ctx.system.name
        )
        mixed_top = ctx.register_output(
            "mixed_top", "%s_mixed.top" % ctx.system.name
        )
        itp_rel = "%s_cosolvent_%s.itp" % (
            ctx.system.name,
            ctx.params["name"],
        )
        final_itp = ctx.register_output("cosolvent_itp", itp_rel)
        include_itp = os.path.join(ctx.step_dir, itp_rel)
        report = ctx.register_output(
            "cosolvent_report", "%s_cosolvent.json" % ctx.system.name
        )
        return [
            (
                "py",
                prepare_cosolvent_topology,
                (
                    source_top,
                    mixed_top,
                    itp,
                    final_itp,
                    include_itp,
                    ctx.params["name"],
                    info["nmol"],
                ),
                {},
            )
        ] + list(super().actions(ctx)) + [
            (
                "py",
                write_cosolvent_report,
                (
                    report,
                    box,
                    mixed_gro,
                    unit_gro,
                    ctx.params["name"],
                    info["mode"],
                    info["nmol"],
                    info["nominal_molarity"],
                    info["nominal_volume_fraction"],
                    ctx.params["seed"],
                    ctx.params["tries"],
                    ctx.params["charge"],
                ),
                {},
            )
        ]

    def build_commands(self, ctx):
        box = ctx.get_input("box_gro")
        _itp, unit_gro = self._resolved_paths(ctx)
        info = self._count_info(ctx, box)
        mixed_gro = ctx.register_output(
            "mixed_gro", "%s_mixed.gro" % ctx.system.name
        )
        args = [
            "insert-molecules",
            "-f",
            box,
            "-ci",
            unit_gro,
            "-nmol",
            str(info["nmol"]),
            "-try",
            str(ctx.params["tries"]),
            "-seed",
            str(ctx.params["seed"]),
            "-o",
            mixed_gro,
        ]
        if ctx.params["radius"] > 0:
            args += ["-radius", str(ctx.params["radius"])]
        return [("gmx", args, None)]

    def resolve_inputs(self, system, registry=None) -> list:
        top = "complex_top" if system.has_ligands else "topol_top"
        if registry is not None and registry.get("posre_top"):
            top = "posre_top"
        return ["box_gro", top]
