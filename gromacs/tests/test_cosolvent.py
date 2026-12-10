"""Cosolvent insertion, topology safety and box-volume tests."""

from __future__ import annotations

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

        out = StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(out):
            main(["plan", "-w", workflow, "-s", systems, "--system", "protA"])
        self.assertIn("gmx insert-molecules", out.getvalue())
        self.assertIn("-nmol 3", out.getvalue())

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
