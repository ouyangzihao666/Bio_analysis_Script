"""Solvation step."""

from __future__ import annotations

import json

from mdkit import topology
from mdkit.io import atomic_write_json
from mdkit.steps.base import Step


def write_solvent_composition_report(
    solvated_top: str,
    cosolvent_report: str,
    report_path: str,
):
    """Write the actual post-solvate BDO/water composition."""
    from mdkit.steps.cosolvent import read_molecule_counts

    counts = read_molecule_counts(solvated_top)
    with open(cosolvent_report, "r", encoding="utf-8") as fh:
        source = json.load(fh)
    component = counts.get(source["molecule"], 0)
    sol = counts.get("SOL", 0)
    components = {}
    solvent_volume = None
    solvent_mass = None
    properties = source.get("solvent_components") or {}
    water_density = (
        properties.get("SOL", {}).get("density_g_cm3")
        or 0.997047
    )
    water_mw = (
        properties.get("SOL", {}).get("molecular_weight")
        or 18.01528
    )
    properties = dict(properties)
    properties.setdefault(
        "SOL",
        {
            "molecule": "SOL",
            "molecular_weight": water_mw,
            "density_g_cm3": water_density,
        },
    )
    if properties:
        solvent_volume = 0.0
        solvent_mass = 0.0
        for name, props in properties.items():
            count = int(counts.get(name, 0))
            if count <= 0:
                continue
            mw = float(props["molecular_weight"])
            density = float(props["density_g_cm3"])
            n_a = 6.02214076e23
            v_mol = mw / (density * n_a) * 1e21
            mass_g = count * mw / n_a
            components[name] = {
                "molecule": name,
                "molecules": count,
                "molecular_weight": mw,
                "density_g_cm3": density,
                "molecular_volume_nm3": v_mol,
                "mass_g": mass_g,
            }
            solvent_volume += count * v_mol
            solvent_mass += mass_g
    component_record = components.get(source["molecule"], {})
    component_volume = (
        component_record.get("molecules", 0)
        * component_record.get("molecular_volume_nm3", 0.0)
    )
    report = {
        "mdkit_version": source.get("mdkit_version"),
        "molecule": source["molecule"],
        "component_molecules": component,
        "bdo_molecules": component,
        "sol_molecules": sol,
        "solvent_components": components,
        "solvent_volume_nm3": (
            round(solvent_volume, 6)
            if solvent_volume is not None
            else None
        ),
        "solvent_mass_g": (
            round(solvent_mass, 6)
            if solvent_mass is not None
            else None
        ),
        "solvent_volume_fraction": (
            round(component_volume / solvent_volume, 6)
            if solvent_volume is not None and solvent_volume > 0
            else None
        ),
        "molarity": (
            round(component / (0.6022 * solvent_volume), 6)
            if solvent_volume is not None and solvent_volume > 0
            else None
        ),
    }
    atomic_write_json(report_path, report, prefix=".solvate_report_")
    return report


class SolvateStep(Step):
    name = "solvate"
    version = "26.1213.4"
    description = "gmx solvate 添加溶剂（拓扑副本自包含，模板不被修改）"
    passthrough_extra_args = True
    inputs = ["box_gro"]
    outputs = [
        ("solv_gro", "{system}_solv.gro", False),
        ("solvated_top", "{system}_solv.top", False),
        ("solvate_report", "{system}_solvate.json", True),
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
        actions = [
            ("py", topology.absolutize_includes, (top, solv_top), {})
        ] + [tuple(item) for item in super().actions(ctx)]
        if self._uses_cosolvent(ctx):
            report = ctx.register_output(
                "solvate_report", "%s_solvate.json" % ctx.system.name
            )
            actions.append(
                (
                    "py",
                    write_solvent_composition_report,
                    (
                        solv_top,
                        ctx.registry.require(
                            "cosolvent_report", self.name
                        ),
                        report,
                    ),
                    {},
                )
            )
        return actions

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
