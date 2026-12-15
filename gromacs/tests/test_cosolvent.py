"""Cosolvent insertion, topology safety and box-volume tests."""

from __future__ import annotations

import glob
import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from mdkit import gro, topology
from mdkit.cli import main
from mdkit.config import load_systems, load_workflow
from mdkit.runner import Runner
from mdkit.exceptions import StepError
from mdkit.steps.cosolvent import (
    calibrate_cosolvent,
    composition_metric,
    concentration_to_count,
    molecule_volume_nm3,
    resolve_cosolvent_count,
    write_cosolvent_report,
)

from tests.helpers import TempWorkspace, make_fake_gmx, with_fake_path


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MDP_DIR = os.path.join(REPO, "configs", "mdp")


BDO_ITP = """[ atomtypes ]
c3 c3 6 0.0 0.0 A 3.39771e-01 4.51035e-01
h1 h1 1 0.0 0.0 A 2.42200e-01 8.70272e-02
oh oh 8 0.0 0.0 A 3.24287e-01 3.89112e-01

[ moleculetype ]
BDO 3

[ atoms ]
1 c3 1 BDO C1 1 0.0 12.01
2 oh 1 BDO O1 2 0.0 16.00
3 h1 1 BDO H1 3 0.0 1.008
4 h1 1 BDO H2 4 0.0 1.008
"""

def _gro(natoms, resname):
    lines = ["BDO", str(natoms)]
    for index in range(1, natoms + 1):
        lines.append(
            "%5d%-5s%5s%5d%8.3f%8.3f%8.3f"
            % (1, resname, "A%d" % index, index, 0.1, 0.1, 0.1)
        )
    lines.append("   3.000   3.000   3.000")
    return "\n".join(lines) + "\n"


BDO_GRO = _gro(4, "BDO")


class CosolventTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()
        self.ws.add_protein()
        self.fake_bin = make_fake_gmx()
        self.env = with_fake_path(self.fake_bin)
        self.itp = self.ws.write("BDO.itp", BDO_ITP)
        self.unit_gro = self.ws.write("BDO.gro", BDO_GRO)

    def tearDown(self):
        self.ws.cleanup()

    def test_volume_and_count_formulas(self):
        self.assertAlmostEqual(
            molecule_volume_nm3(90.12, 1.0053),
            0.14885882894,
            places=10,
        )
        self.assertAlmostEqual(
            gro.box_volume_nm3("9 9 9 0 0 0 0 0 0"), 729.0
        )
        self.assertAlmostEqual(
            gro.box_volume_nm3(
                "7.75813 7.31444 6.33449 0 0 2.58604 0 -2.58604 3.65722"
            ),
            359.45935382429946,
        )
        count = resolve_cosolvent_count(
            {"molarity": 4.46}, 729.0
        )
        self.assertIn(count["nmol"], (1958, 1959))
        fraction = resolve_cosolvent_count(
            {
                "volume_fraction": 0.4,
                "density": 1.0053,
                "mw": 90.12,
            },
            729.0,
        )
        self.assertIn(fraction["nmol"], (1958, 1959))

    def test_all_concentration_units_round_trip(self):
        cases = {
            "mol/L": 1.2,
            "g/L": 100.0,
            "v/v%": 10.0,
            "w/v%": 10.0,
            "v/w%": 10.0,
            "w/w%": 10.0,
        }
        mw = 90.12
        v_mol = molecule_volume_nm3(mw, 1.0053)
        solvent_mass_g = 3.0e-19
        for unit, value in cases.items():
            with self.subTest(unit=unit):
                count = concentration_to_count(
                    unit, value, 300.0, solvent_mass_g, mw, v_mol
                )
                actual = composition_metric(
                    unit, count, 300.0, solvent_mass_g, mw, v_mol
                )
                self.assertAlmostEqual(
                    actual, value, delta=max(0.5, value * 0.005)
                )

    def test_topology_is_copied_and_duplicate_atomtypes_are_removed(self):
        fme = self.ws.write(
            "FME.itp",
            "[ atomtypes ]\n"
            "c3 c3 6 0.0 0.0 A 3.39771e-01 4.51035e-01\n"
            "h1 h1 1 0.0 0.0 A 2.42200e-01 8.70272e-02\n"
            "[ moleculetype ]\nFME 3\n",
        )
        top = self.ws.write(
            "complex.top",
            '[ defaults ]\n1 2 yes 0.5 0.5\n'
            '#include "forcefield.itp"\n'
            '#include "%s"\n'
            "[ moleculetype ]\nProtein 3\n[ atoms ]\n"
            "1 c3 1 PRO C1 1 0.0 12.0\n"
            "[ molecules ]\nProtein 1\nFME 1\n" % fme,
        )
        before = open(top, "rb").read()
        dst = os.path.join(self.ws.root, "mixed.top")
        include = os.path.join(self.ws.root, "BDO_clean.itp")
        result = topology.prepare_cosolvent_topology(
            top, dst, self.itp, include, include, "BDO", 3
        )
        self.assertEqual(open(top, "rb").read(), before)
        content = open(dst, encoding="utf-8").read()
        self.assertIn("#include \"%s\"" % include, content)
        self.assertIn("BDO          3", content)
        self.assertEqual(result["atomtypes_added"], 1)
        self.assertNotIn("[ atomtypes ]", open(include, encoding="utf-8").read())
        self.assertNotIn("c3 c3", content)
        self.assertNotIn("h1 h1", content)
        self.assertEqual(content.count("oh oh"), 1)

    def test_workflow_uses_mixed_inputs_before_solvate(self):
        workflow = self.ws.write(
            "workflow.yaml",
            "name: cosolvent\nfailure_policy: continue\nlayout: per_step\n"
            "mdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "  - step: protein_prep\n"
            "  - step: box\n"
            "  - step: cosolvent\n"
            "    params:\n"
            "      itp: BDO.itp\n"
            "      gro: BDO.gro\n"
            "      name: BDO\n"
            "      nmol: 3\n"
            "      seed: 7\n"
            "  - step: solvate\n"
            "  - step: ions\n"
            "    params:\n"
            "      positive_ion: NA\n"
            "      negative_ion: CL\n"
            "  - step: em\n" % MDP_DIR,
        )
        systems = self.ws.systems_yaml(
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )
        with patch.dict(os.environ, self.env):
            cfg = load_workflow(workflow)
            systems_cfg = load_systems(systems)
            runner = Runner(
                cfg, systems_cfg, systems_cfg.resolve_work_dir(), log=None
            )
            code = runner.run()
        self.assertEqual(code, 0)
        run_dir = os.path.join(self.ws.root, "result", "protA")
        mixed = os.path.join(run_dir, "04_cosolvent", "protA_mixed.top")
        solv = os.path.join(run_dir, "05_solvate", "protA_solv.top")
        self.assertIn("BDO          3", open(mixed, encoding="utf-8").read())
        solv_text = open(solv, encoding="utf-8").read()
        self.assertIn("BDO          3", solv_text)
        self.assertIn("SOL 1", solv_text)
        solvate_report = os.path.join(
            run_dir, "05_solvate", "protA_solvate.json"
        )
        with open(solvate_report, encoding="utf-8") as fh:
            composition = json.load(fh)
        self.assertEqual(composition["bdo_molecules"], 3)
        self.assertEqual(composition["sol_molecules"], 1)

        out = StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(out):
            main(["plan", "-w", workflow, "-s", systems, "--system", "protA"])
        self.assertIn("gmx insert-molecules", out.getvalue())
        self.assertIn("-nmol 3", out.getvalue())

    def test_solvent_fraction_plan_uses_downstream_solvate_water_box(self):
        custom_water = self.ws.write("custom-water.gro", "")
        workflow = self.ws.write(
            "workflow_solvent_fraction.yaml",
            "name: cosolvent-solvent-fraction\n"
            "failure_policy: continue\nlayout: per_step\n"
            "mdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "  - step: protein_prep\n"
            "  - step: box\n"
            "  - step: cosolvent\n"
            "    params:\n"
            "      itp: BDO.itp\n"
            "      gro: BDO.gro\n"
            "      name: BDO\n"
            "      concentration: 10\n"
            '      unit: "v/v%%"\n'
            "      density: 1.0053\n"
            "      mw: 90.12\n"
            "  - step: solvate\n"
            "    params:\n"
            "      solvent: custom-water.gro\n" % MDP_DIR,
        )
        systems = self.ws.systems_yaml(
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )
        out = StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(out):
            code = main(
                [
                    "plan",
                    "-w",
                    workflow,
                    "-s",
                    systems,
                    "--system",
                    "protA",
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        cosolvent = next(
            step
            for step in data["systems"][0]["steps"]
            if step["step"] == "cosolvent"
        )
        command = "\n".join(cosolvent["commands"])
        self.assertIn("calibrate_cosolvent", command)
        self.assertIn(custom_water, command)

    def test_box_volume_fraction_basis_keeps_legacy_direct_command(self):
        workflow = self.ws.write(
            "workflow_box_fraction.yaml",
            "name: cosolvent-box-fraction\n"
            "failure_policy: continue\nlayout: per_step\n"
            "mdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "  - step: protein_prep\n"
            "  - step: box\n"
            "  - step: cosolvent\n"
            "    params:\n"
            "      itp: BDO.itp\n"
            "      gro: BDO.gro\n"
            "      name: BDO\n"
            "      volume_fraction: 0.1\n"
            "      volume_fraction_basis: box\n"
            "      density: 1.0053\n"
            "      mw: 90.12\n"
            "  - step: solvate\n" % MDP_DIR,
        )
        systems = self.ws.systems_yaml(
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )
        self.ws.write(
            "result/protA/03_box/protA_waterbox.gro",
            _gro(8, "PROT").replace(
                "   3.000   3.000   3.000",
                "   9.000   9.000   9.000",
            ),
        )
        self.ws.write(
            "result/protA/02_protein_prep/protA_topol.top",
            "[ molecules ]\nProtein 1\n",
        )
        out = StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(out):
            code = main(
                ["plan", "-w", workflow, "-s", systems, "--system", "protA"]
            )
        self.assertEqual(code, 0)
        self.assertIn("gmx insert-molecules", out.getvalue())
        self.assertNotIn("calibrate_cosolvent", out.getvalue())

    def test_repeated_cosolvent_steps_chain_two_components(self):
        dms_itp = self.ws.write(
            "DMS.itp",
            BDO_ITP.replace("BDO", "DMS"),
        )
        dms_gro = self.ws.write(
            "DMS.gro",
            BDO_GRO.replace("BDO", "DMS"),
        )
        workflow = self.ws.write(
            "workflow_two_cosolvents.yaml",
            "name: two-cosolvents\nfailure_policy: continue\n"
            "layout: per_step\nmdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "  - step: protein_prep\n"
            "  - step: box\n"
            "  - step: cosolvent\n"
            "    params:\n"
            "      itp: BDO.itp\n"
            "      gro: BDO.gro\n"
            "      name: BDO\n"
            "      nmol: 3\n"
            "      density: 1.0053\n"
            "      mw: 90.12\n"
            "  - step: cosolvent\n"
            "    params:\n"
            "      itp: DMS.itp\n"
            "      gro: DMS.gro\n"
            "      name: DMS\n"
            "      nmol: 2\n"
            "      density: 1.1\n"
            "      mw: 78.13\n"
            "  - step: solvate\n" % MDP_DIR,
        )
        systems = self.ws.systems_yaml(
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )
        with patch.dict(os.environ, self.env):
            cfg = load_workflow(workflow)
            systems_cfg = load_systems(systems)
            runner = Runner(
                cfg, systems_cfg, systems_cfg.resolve_work_dir(), log=None
            )
            self.assertEqual(runner.run(), 0)
        run_dir = os.path.join(self.ws.root, "result", "protA")
        mixed = os.path.join(run_dir, "05_cosolvent", "protA_mixed.top")
        with open(mixed, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("BDO          3", text)
        self.assertIn("DMS          2", text)
        with open(
            os.path.join(run_dir, "06_solvate", "protA_solvate.json"),
            encoding="utf-8",
        ) as fh:
            report = json.load(fh)
        self.assertEqual(report["solvent_components"]["BDO"]["molecules"], 3)
        self.assertEqual(report["solvent_components"]["DMS"]["molecules"], 2)

    def test_solvent_fraction_calibration_and_temp_cleanup(self):
        top = self.ws.write(
            "source.top",
            '[ defaults ]\n1 2 yes 0.5 0.5\n'
            "#include \"forcefield.itp\"\n"
            "[ molecules ]\nProtein 1\n",
        )
        box = self.ws.write("box-9nm.gro", _gro(8, "PROT").replace(
            "   3.000   3.000   3.000", "   9.000   9.000   9.000"
        ))
        mixed = os.path.join(self.ws.root, "mixed.gro")
        mixed_top = os.path.join(self.ws.root, "mixed.top")
        final_itp = os.path.join(self.ws.root, "BDO_clean.itp")
        report = os.path.join(self.ws.root, "cosolvent.json")
        step_dir = os.path.join(self.ws.root, "cosolvent-step")
        os.makedirs(step_dir)
        env = dict(self.env)
        env["FAKE_GMX_SOLVATE_SOL_COUNT"] = "1000"
        with patch.dict(os.environ, env):
            result = calibrate_cosolvent(
                box,
                top,
                self.itp,
                self.unit_gro,
                mixed,
                mixed_top,
                final_itp,
                final_itp,
                report,
                step_dir,
                None,
                "BDO",
                10.0,
                "v/v%",
                1.0053,
                90.12,
                0.997047,
                18.01528,
                "spc216.gro",
                1,
                300,
                0.0,
                0.0,
                [],
                0.01,
            )
        self.assertEqual(result["volume_fraction_basis"], "solvent")
        self.assertEqual(result["water_only_sol_molecules"], 1000)
        self.assertGreater(result["final_bdo_molecules"], 0)
        self.assertAlmostEqual(
            result["nominal_volume_fraction"], 0.1, delta=0.01
        )
        self.assertEqual(
            glob.glob(os.path.join(step_dir, ".cosolvent_calibration_*")),
            [],
        )

    def test_partial_insertion_fails(self):
        box = self.ws.write("box.gro", _gro(2, "PROT"))
        mixed = self.ws.write(
            "mixed.gro",
            _gro(2 + 4 * 2, "BDO"),
        )
        report = os.path.join(self.ws.root, "report.json")
        with self.assertRaises(StepError):
            write_cosolvent_report(
                report,
                box,
                mixed,
                self.unit_gro,
                "BDO",
                "nmol",
                3,
                0.0,
                None,
                1,
                300,
                0.0,
            )


if __name__ == "__main__":
    unittest.main()
