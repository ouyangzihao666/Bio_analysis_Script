"""Insert cosolvent molecules before the water solvation step."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from mdkit import __version__, doctor, gro, topology
from mdkit.exceptions import ConfigError, StepError
from mdkit.io import atomic_write_json
from mdkit.steps.base import Step


_SECTION_HEADER = re.compile(r"^\s*\[\s*([^\]]+)\s*\]\s*$")
CONCENTRATION_UNITS = (
    "mol/L",
    "g/L",
    "v/v%",
    "w/v%",
    "v/w%",
    "w/w%",
)


def molecule_volume_nm3(molecular_weight: float, density_g_cm3: float) -> float:
    """Return the nominal molecular volume in nm^3."""
    if molecular_weight <= 0 or density_g_cm3 <= 0:
        raise ConfigError("计算分子体积需要正的 molecular_weight 和 density")
    n_a = 6.02214076e23
    return molecular_weight / (density_g_cm3 * n_a) * 1e21


def concentration_to_count(
    unit: str,
    value: float,
    solvent_volume_nm3: float,
    solvent_mass_g: float,
    molecular_weight: float,
    molecular_volume_nm3: float,
) -> int:
    """Convert a target concentration/ratio to a component molecule count."""
    if unit not in CONCENTRATION_UNITS:
        raise ConfigError(
            "cosolvent unit 必须是: %s" % ", ".join(CONCENTRATION_UNITS)
        )
    if unit == "mol/L":
        denominator = 1.0 - value * 0.6022 * molecular_volume_nm3
        if denominator <= 0:
            raise ConfigError("mol/L 目标浓度过高，无法由给定分子体积实现")
        count = value * 0.6022 * solvent_volume_nm3 / denominator
    elif unit == "g/L":
        denominator = molecular_weight - value * 0.6022 * molecular_volume_nm3
        if denominator <= 0:
            raise ConfigError("g/L 目标浓度过高，无法由给定分子体积实现")
        count = value * 0.6022 * solvent_volume_nm3 / denominator
    elif unit == "v/v%":
        fraction = value / 100.0
        if not 0 < fraction < 1:
            raise ConfigError("v/v% 必须大于 0 且小于 100")
        count = fraction * solvent_volume_nm3 / (
            (1.0 - fraction) * molecular_volume_nm3
        )
    elif unit == "w/v%":
        denominator = molecular_weight - value * 6.02214076 * molecular_volume_nm3
        if denominator <= 0:
            raise ConfigError("w/v% 目标值过高，无法由给定分子体积实现")
        count = value * 6.02214076 * solvent_volume_nm3 / denominator
    elif unit == "v/w%":
        fraction = value / 100.0
        numerator = fraction * solvent_mass_g
        denominator = (
            molecular_volume_nm3 * 1e-21
            - fraction * molecular_weight / 6.02214076e23
        )
        if denominator <= 0:
            raise ConfigError("v/w% 目标值过高，无法由给定分子体积实现")
        count = numerator / denominator
    else:
        fraction = value / 100.0
        if not 0 < fraction < 1:
            raise ConfigError("w/w% 必须大于 0 且小于 100")
        count = (
            fraction
            * solvent_mass_g
            * 6.02214076e23
            / ((1.0 - fraction) * molecular_weight)
        )
    return _normalized_count(int(round(count)))


def composition_metric(
    unit: str,
    component_count: int,
    base_volume_nm3: float,
    base_mass_g: float,
    molecular_weight: float,
    molecular_volume_nm3: float,
) -> float:
    """Return the achieved metric for a proposed component count."""
    n_a = 6.02214076e23
    volume = base_volume_nm3 + component_count * molecular_volume_nm3
    mass = base_mass_g + component_count * molecular_weight / n_a
    if unit == "mol/L":
        return component_count / (0.6022 * volume)
    if unit == "g/L":
        return component_count * molecular_weight / (0.6022 * volume)
    if unit == "v/v%":
        return 100.0 * component_count * molecular_volume_nm3 / volume
    if unit == "w/v%":
        return (
            component_count
            * molecular_weight
            / (6.02214076 * volume)
        )
    if unit == "v/w%":
        component_volume_ml = component_count * molecular_volume_nm3 * 1e-21
        return 100.0 * component_volume_ml / mass
    if unit == "w/w%":
        component_mass = component_count * molecular_weight / n_a
        return 100.0 * component_mass / mass
    raise ConfigError("未知 cosolvent unit: %s" % unit)


def read_molecule_counts(top_path: str) -> dict:
    """Read molecule counts from a GROMACS topology ``[ molecules ]`` block."""
    counts = {}
    in_molecules = False
    with open(top_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            match = _SECTION_HEADER.match(line)
            if match:
                in_molecules = match.group(1).strip().lower() == "molecules"
                continue
            if not in_molecules:
                continue
            stripped = line.split(";", 1)[0].strip()
            if not stripped:
                continue
            fields = stripped.split()
            if len(fields) < 2:
                continue
            try:
                count = int(fields[1])
            except ValueError:
                continue
            counts[fields[0]] = counts.get(fields[0], 0) + count
    return counts


def _component_record(
    molecule: str, count: int, molecular_weight: float, density: float
) -> dict:
    v_mol = molecule_volume_nm3(molecular_weight, density)
    return {
        "molecule": molecule,
        "molecules": count,
        "molecular_weight": molecular_weight,
        "density_g_cm3": density,
        "molecular_volume_nm3": v_mol,
        "mass_g": count * molecular_weight / 6.02214076e23,
    }


def _load_previous_components(report_path):
    if not report_path or not os.path.isfile(report_path):
        return {}
    with open(report_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    components = {}
    for name, record in (data.get("solvent_components") or {}).items():
        if name == "SOL":
            continue
        try:
            components[name] = {
                "molecular_weight": float(record["molecular_weight"]),
                "density_g_cm3": float(record["density_g_cm3"]),
            }
        except (KeyError, TypeError, ValueError):
            continue
    return components


def _solvent_state_from_counts(
    counts: dict,
    component_properties: dict,
    water_mw: float,
    water_density: float,
):
    components = {}
    volume = 0.0
    mass = 0.0
    water_count = int(counts.get("SOL", 0))
    if water_count > 0:
        water = _component_record("SOL", water_count, water_mw, water_density)
        components["SOL"] = water
        volume += water["molecules"] * water["molecular_volume_nm3"]
        mass += water["mass_g"]
    for name, props in component_properties.items():
        count = int(counts.get(name, 0))
        if count <= 0:
            continue
        record = _component_record(
            name,
            count,
            float(props["molecular_weight"]),
            float(props["density_g_cm3"]),
        )
        components[name] = record
        volume += record["molecules"] * record["molecular_volume_nm3"]
        mass += record["mass_g"]
    return {"components": components, "volume_nm3": volume, "mass_g": mass}


def _run_gmx(args, cwd: str) -> str:
    gmx = shutil.which("gmx")
    if not gmx:
        raise StepError("共溶剂校准需要 gmx，但当前 PATH 中未找到")
    proc = subprocess.run(
        [gmx] + [str(arg) for arg in args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout or "").splitlines()[-30:])
        raise StepError(
            "共溶剂校准命令失败（退出码 %d）: gmx %s\n%s"
            % (proc.returncode, " ".join(str(a) for a in args), tail)
        )
    return proc.stdout or ""


def _copy_topology(src_top: str, dst_top: str) -> None:
    topology.absolutize_includes(src_top, dst_top)


def _normalized_count(count: int) -> int:
    if count < 1:
        raise ConfigError(
            "共溶剂计算得到的分子数为 %d；请检查盒子体积或目标浓度" % count
        )
    if count > 100000:
        raise ConfigError(
            "共溶剂计算得到的分子数 %d 超过上限 100000" % count
        )
    return count


def _resolve_water_box(value: str, base_dir: str) -> str:
    value = os.path.expanduser(str(value))
    if os.path.isabs(value):
        return value
    candidate = os.path.abspath(os.path.join(base_dir, value))
    if os.path.exists(candidate):
        return candidate
    return value


def _solvate_water_box(ctx) -> str:
    """Use the downstream solvate step's configured ``solvent`` value."""
    default = "spc216.gro"
    if ctx.workflow is None:
        return default
    solvate = ctx.steps.get("solvate") if ctx.steps else None
    if solvate is None:
        return default
    current_index = ctx.spec.index if ctx.spec is not None else -1
    for spec in ctx.workflow.steps:
        if spec.index <= current_index or spec.name != "solvate":
            continue
        merged = {
            key: value
            for key, value in ctx.workflow.defaults.items()
            if key in solvate.param_schema
        }
        merged.update(spec.params)
        merged.update(ctx.system.overrides.get("solvate", {}))
        params = solvate.validate_params(merged)
        return _resolve_water_box(params["solvent"], ctx.workflow.base_dir)
    return default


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


def _water_only_count(
    source_top: str,
    box_gro: str,
    water_box: str,
    temp_dir: str,
    stem: str,
) -> int:
    top = os.path.join(temp_dir, stem + ".top")
    out_gro = os.path.join(temp_dir, stem + ".gro")
    _copy_topology(source_top, top)
    _run_gmx(
        [
            "solvate",
            "-cp",
            os.path.abspath(box_gro),
            "-cs",
            water_box,
            "-o",
            out_gro,
            "-p",
            top,
        ],
        temp_dir,
    )
    count = read_molecule_counts(top).get("SOL", 0)
    if count <= 0:
        raise StepError("纯水校准未在拓扑中生成 SOL 分子")
    return count


def _prototype_solvent_mix(
    source_top: str,
    source_itp: str,
    box_gro: str,
    unit_gro: str,
    water_box: str,
    temp_dir: str,
    name: str,
    count: int,
    seed: int,
    tries: int,
    radius: float,
    extra_args,
) -> int:
    stem = "prototype_%d" % count
    mixed_gro = os.path.join(temp_dir, stem + ".gro")
    top = os.path.join(temp_dir, stem + ".top")
    clean_itp = os.path.join(temp_dir, stem + "_clean.itp")
    prepare_cosolvent_topology(
        source_top,
        top,
        source_itp,
        clean_itp,
        clean_itp,
        name,
        count,
    )
    args = [
        "insert-molecules",
        "-f",
        os.path.abspath(box_gro),
        "-ci",
        os.path.abspath(unit_gro),
        "-nmol",
        str(count),
        "-try",
        str(tries),
        "-seed",
        str(seed),
        "-o",
        mixed_gro,
    ]
    if radius > 0:
        args += ["-radius", str(radius)]
    args += list(extra_args)
    _run_gmx(args, temp_dir)
    solvated_top = os.path.join(temp_dir, stem + "_solvated.top")
    shutil.copyfile(top, solvated_top)
    _run_gmx(
        [
            "solvate",
            "-cp",
            mixed_gro,
            "-cs",
            water_box,
            "-o",
            os.path.join(temp_dir, stem + "_solvated.gro"),
            "-p",
            solvated_top,
        ],
        temp_dir,
    )
    water_count = read_molecule_counts(solvated_top).get("SOL", 0)
    if water_count <= 0:
        raise StepError("共溶剂预演未在拓扑中生成 SOL 分子")
    return water_count


def calibrate_cosolvent(
    box_gro,
    source_top,
    source_itp,
    unit_gro,
    mixed_gro,
    mixed_top,
    final_itp,
    include_itp,
    report_path,
    temp_root,
    previous_report,
    name,
    concentration,
    unit,
    density,
    mw,
    water_density,
    water_mw,
    water_box,
    seed,
    tries,
    radius,
    charge,
    extra_args,
    fraction_tolerance,
):
    """Calibrate solvent-phase composition, then insert and build topology."""
    temp_dir = tempfile.mkdtemp(
        prefix=".cosolvent_calibration_", dir=os.path.abspath(temp_root)
    )
    try:
        box_volume = gro.read_box_volume_nm3(box_gro)
        v_bdo = molecule_volume_nm3(mw, density)
        v_water = molecule_volume_nm3(water_mw, water_density)
        previous_props = _load_previous_components(previous_report)
        component_props = dict(previous_props)
        component_props[name] = {
            "molecular_weight": float(mw),
            "density_g_cm3": float(density),
        }
        water_only_counts = read_molecule_counts(source_top)
        water_only_counts["SOL"] = _water_only_count(
            source_top,
            box_gro,
            water_box,
            temp_dir,
            "water_only",
        )
        water_only_sol = water_only_counts["SOL"]
        source_state = _solvent_state_from_counts(
            water_only_counts,
            previous_props,
            water_mw,
            water_density,
        )
        count = concentration_to_count(
            unit,
            concentration,
            source_state["volume_nm3"],
            source_state["mass_g"],
            mw,
            v_bdo,
        )
        initial_count = count
        calibration_iterations = 0
        base_state = source_state
        actual_metric = composition_metric(
            unit,
            count,
            base_state["volume_nm3"],
            base_state["mass_g"],
            mw,
            v_bdo,
        )
        target_metric = float(concentration)
        metric_tolerance = (
            fraction_tolerance * 100.0
            if unit.endswith("%")
            else fraction_tolerance
        )

        for _attempt in range(3):
            calibration_iterations += 1
            prototype_sol = _prototype_solvent_mix(
                source_top,
                source_itp,
                box_gro,
                unit_gro,
                water_box,
                temp_dir,
                name,
                count,
                seed,
                tries,
                radius,
                extra_args,
            )
            prototype_counts = read_molecule_counts(source_top)
            prototype_counts["SOL"] = prototype_sol
            prototype_counts[name] = count
            prototype_state = _solvent_state_from_counts(
                prototype_counts,
                component_props,
                water_mw,
                water_density,
            )
            base_volume = (
                prototype_state["volume_nm3"] - count * v_bdo
            )
            base_mass = (
                prototype_state["mass_g"]
                - count * mw / 6.02214076e23
            )
            base_state = {
                "components": prototype_state["components"],
                "volume_nm3": max(0.0, base_volume),
                "mass_g": max(0.0, base_mass),
            }
            actual_metric = composition_metric(
                unit,
                count,
                base_state["volume_nm3"],
                base_state["mass_g"],
                mw,
                v_bdo,
            )
            if abs(actual_metric - target_metric) <= metric_tolerance:
                break
            corrected = concentration_to_count(
                unit,
                concentration,
                base_state["volume_nm3"],
                base_state["mass_g"],
                mw,
                v_bdo,
            )
            if corrected == count:
                break
            count = corrected

        args = [
            "insert-molecules",
            "-f",
            os.path.abspath(box_gro),
            "-ci",
            os.path.abspath(unit_gro),
            "-nmol",
            str(count),
            "-try",
            str(tries),
            "-seed",
            str(seed),
            "-o",
            os.path.abspath(mixed_gro),
        ]
        if radius > 0:
            args += ["-radius", str(radius)]
        args += list(extra_args)
        _run_gmx(args, temp_dir)
        prepare_cosolvent_topology(
            source_top,
            mixed_top,
            source_itp,
            final_itp,
            include_itp,
            name,
            count,
        )

        solvent_volume = base_state["volume_nm3"] + count * v_bdo
        nominal_molarity = count / (0.6022 * solvent_volume)
        nominal_fraction = count * v_bdo / solvent_volume
        predicted_sol = int(
            round(
                (base_state["components"].get("SOL", {}).get("molecules", 0))
            )
        )
        final_components = dict(base_state["components"])
        final_components[name] = _component_record(
            name, count, mw, density
        )

        report = write_cosolvent_report(
            report_path,
            box_gro,
            mixed_gro,
            unit_gro,
            name,
            unit,
            count,
            nominal_molarity,
            nominal_fraction,
            seed,
            tries,
            charge,
            extra={
                "volume_fraction_basis": "solvent",
                "concentration": concentration,
                "unit": unit,
                "target_volume_fraction": (
                    concentration / 100.0
                    if unit in ("v/v%", "w/v%", "v/w%", "w/w%")
                    else None
                ),
                "target_molarity": (
                    concentration if unit == "mol/L" else None
                ),
                "fraction_tolerance": fraction_tolerance,
                "water_only_sol_molecules": water_only_sol,
                "initial_bdo_molecules": initial_count,
                "final_bdo_molecules": count,
                "predicted_sol_molecules": predicted_sol,
                "calibration_iterations": calibration_iterations,
                "solvent_volume_nm3": round(solvent_volume, 6),
                "solvent_mass_g": (
                    base_state["mass_g"]
                    + count * mw / 6.02214076e23
                ),
                "box_volume_fraction": count * v_bdo / box_volume,
                "bdo_molecular_volume_nm3": v_bdo,
                "water_molecular_volume_nm3": v_water,
                "actual_metric": actual_metric,
                "solvent_components": final_components,
            },
        )
        print(
            "COSOLVENT_CALIBRATED nmol=%d unit=%s value=%.6f actual=%.6f"
            % (count, unit, concentration, actual_metric)
        )
        return report
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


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
    extra=None,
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
    if extra:
        report.update(extra)
    atomic_write_json(report_path, report, prefix=".cosolvent_report_")
    return report


class CosolventStep(Step):
    name = "cosolvent"
    version = "26.1213.4"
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
        "concentration": {"type": float, "default": 0.0},
        "unit": {
            "type": str,
            "default": "mol/L",
            "choices": list(CONCENTRATION_UNITS),
        },
        # 兼容旧工作流，新工作流使用 concentration + unit。
        "molarity": {"type": float, "default": 0.0},
        "volume_fraction": {"type": float, "default": 0.0},
        "nmol": {"type": int, "default": 0},
        "density": {"type": float, "default": 0.0},
        "mw": {"type": float, "default": 0.0},
        "volume_fraction_basis": {
            "type": str,
            "default": "solvent",
            "choices": ["solvent", "box"],
        },
        "water_density": {"type": float, "default": 0.997047},
        "water_mw": {"type": float, "default": 18.01528},
        "fraction_tolerance": {"type": float, "default": 0.001},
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
        if merged["concentration"] < 0:
            raise ConfigError("cosolvent concentration 不能为负数")
        if merged["density"] < 0 or merged["mw"] < 0:
            raise ConfigError("cosolvent density/mw 不能为负数")
        if merged["water_density"] <= 0 or merged["water_mw"] <= 0:
            raise ConfigError("cosolvent water_density/water_mw 必须大于 0")
        if merged["fraction_tolerance"] < 0:
            raise ConfigError("cosolvent fraction_tolerance 不能为负数")
        if merged["concentration"] <= 0:
            if merged["molarity"] > 0:
                merged["concentration"] = merged["molarity"]
                merged["unit"] = "mol/L"
            elif (
                merged["volume_fraction"] > 0
                and merged["volume_fraction_basis"] != "box"
            ):
                merged["concentration"] = merged["volume_fraction"] * 100.0
                merged["unit"] = "v/v%"
        if merged["tries"] <= 0:
            raise ConfigError("cosolvent tries 必须大于 0")
        if merged["radius"] < 0:
            raise ConfigError("cosolvent radius 不能为负数")
        if merged["volume_fraction"] < 0 or merged["volume_fraction"] > 0.6:
            raise ConfigError("cosolvent volume_fraction 必须在 0-0.6 之间")
        if (
            merged["nmol"] <= 0
            and merged["concentration"] <= 0
            and not (
                merged["volume_fraction"] > 0
                and merged["volume_fraction_basis"] == "box"
            )
        ):
            raise ConfigError(
                "cosolvent 需要 nmol 或 concentration（配合 unit）；"
                "旧工作流仍可使用 molarity/volume_fraction"
            )
        if merged["concentration"] > 0:
            unit = merged["unit"]
            if merged["mw"] <= 0 or merged["density"] <= 0:
                raise ConfigError(
                    "concentration 模式需要正的 mw 和 density"
                )
            if unit in ("v/v%", "w/v%", "v/w%", "w/w%"):
                if not 0 < merged["concentration"] < 100:
                    raise ConfigError("%s 必须大于 0 且小于 100" % unit)
        return merged

    def run(self, ctx) -> None:
        self.execute(ctx)

    def _needs_solvent_calibration(self, ctx) -> bool:
        params = ctx.params
        if params["nmol"] > 0:
            return False
        return params["concentration"] > 0

    def _top_input(self, ctx) -> str:
        if self._has_previous_cosolvent(ctx):
            previous = ctx.registry.get("mixed_top")
            if previous:
                return previous
        if ctx.registry.get("posre_top"):
            return ctx.get_input("posre_top")
        if ctx.system.has_ligands:
            return ctx.get_input("complex_top")
        return ctx.get_input("topol_top")

    def _box_input(self, ctx) -> str:
        if self._has_previous_cosolvent(ctx):
            previous = ctx.registry.get("mixed_gro")
            if previous:
                return previous
        return ctx.get_input("box_gro")

    @staticmethod
    def _has_previous_cosolvent(ctx) -> bool:
        if ctx.workflow is None or ctx.spec is None:
            return False
        return any(
            spec.index < ctx.spec.index and spec.name == "cosolvent"
            for spec in ctx.workflow.steps
        )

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

    def _calibration_command(self, ctx):
        box = self._box_input(ctx)
        source_top = self._top_input(ctx)
        itp, unit_gro = self._resolved_paths(ctx)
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
        previous_report = (
            ctx.registry.get("cosolvent_report")
            if self._has_previous_cosolvent(ctx)
            else None
        )
        args = [
            box,
            source_top,
            itp,
            unit_gro,
            mixed_gro,
            mixed_top,
            final_itp,
            include_itp,
            report,
            ctx.step_dir,
            previous_report,
            ctx.params["name"],
            ctx.params["concentration"],
            ctx.params["unit"],
            ctx.params["density"],
            ctx.params["mw"],
            ctx.params["water_density"],
            ctx.params["water_mw"],
            self._water_box(ctx),
            ctx.params["seed"],
            ctx.params["tries"],
            ctx.params["radius"],
            ctx.params["charge"],
            shlex.split(ctx.params.get("extra_args") or ""),
            ctx.params["fraction_tolerance"],
        ]
        return (
            "cmd",
            [
                sys.executable,
                "-m",
                "mdkit.call",
                "mdkit.steps.cosolvent",
                "calibrate_cosolvent",
                "--args",
                json.dumps(args, ensure_ascii=False),
            ],
            None,
            None,
        )

    def _water_box(self, ctx) -> str:
        return _solvate_water_box(ctx)

    def actions(self, ctx):
        if self._needs_solvent_calibration(ctx):
            return [self._calibration_command(ctx)]
        box = self._box_input(ctx)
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
        previous_report = (
            ctx.registry.get("cosolvent_report")
            if self._has_previous_cosolvent(ctx)
            else None
        )
        components = {}
        previous_props = _load_previous_components(previous_report)
        source_counts = read_molecule_counts(source_top)
        for component, props in previous_props.items():
            component_count = int(source_counts.get(component, 0))
            if component_count > 0:
                components[component] = _component_record(
                    component,
                    component_count,
                    props["molecular_weight"],
                    props["density_g_cm3"],
                )
        if ctx.params["density"] > 0 and ctx.params["mw"] > 0:
            components[ctx.params["name"]] = _component_record(
                ctx.params["name"],
                info["nmol"],
                ctx.params["mw"],
                ctx.params["density"],
            )
        direct_extra = {
            "unit": "nmol",
            "concentration": None,
            "volume_fraction_basis": (
                "box" if info["mode"] == "volume_fraction" else "explicit"
            ),
            "solvent_components": components,
        }
        if ctx.params["density"] > 0 and ctx.params["mw"] > 0:
            direct_extra["bdo_molecular_volume_nm3"] = molecule_volume_nm3(
                ctx.params["mw"], ctx.params["density"]
            )
            direct_extra["water_molecular_volume_nm3"] = molecule_volume_nm3(
                ctx.params["water_mw"], ctx.params["water_density"]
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
                    direct_extra,
                ),
                {},
            )
        ]

    def build_commands(self, ctx):
        if self._needs_solvent_calibration(ctx):
            return []
        box = self._box_input(ctx)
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

    def resolve_inputs_for(
        self,
        system,
        registry=None,
        *,
        step_spec=None,
        workflow=None,
        chain_prev=False,
    ) -> list:
        if workflow is not None and step_spec is not None:
            has_previous = any(
                spec.index < step_spec.index and spec.name == "cosolvent"
                for spec in workflow.steps
            )
            if has_previous:
                return ["mixed_gro", "mixed_top"]
        return self.resolve_inputs(system, registry)
