"""Built-in protein position-restraint step tests."""

from __future__ import annotations

import hashlib
import os
import unittest

from mdkit.steps import load_builtin_steps
from mdkit.steps.protein_posre import apply_posre_topology
from mdkit.versioning import validate_version

from tests.helpers import TempWorkspace


class ProteinPosreTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def test_builtin_step_is_registered_with_date_version(self):
        step = load_builtin_steps()["protein_posre"]
        self.assertEqual(step.version, "26.1120.1")
        validate_version(step.version)

    def test_restraint_levels_are_rewritten_without_changing_source(self):
        posre = self.ws.write(
            "posre.itp",
            "[ position_restraints ]\n"
            "1 1 1000 1000 1000\n"
            "2 1 1000 1000 1000\n",
        )
        top = self.ws.write(
            "complex.top",
            '#include "forcefield.itp"\n'
            "[ moleculetype ]\nProtein 3\n"
            "#ifdef POSRES\n"
            '#include "%s"\n'
            "#endif\n"
            "[ molecules ]\nProtein 1\n" % posre,
        )
        before = hashlib.sha256(open(top, "rb").read()).hexdigest()
        step_dir = os.path.join(self.ws.root, "06_protein_posre")
        stage = os.path.join(step_dir, ".stage")
        os.makedirs(stage)
        dst = os.path.join(stage, "protein_complex.top")
        apply_posre_topology(
            top,
            dst,
            stage,
            step_dir,
            {"POSRES_PROT_50": 20920, "POSRES_PROT_10": 4184},
        )
        after = hashlib.sha256(open(top, "rb").read()).hexdigest()
        self.assertEqual(before, after)
        content = open(dst, encoding="utf-8").read()
        self.assertIn("#ifdef POSRES_PROT_50", content)
        self.assertIn("#ifdef POSRES_PROT_10", content)
        self.assertIn(
            '#include "%s"' % os.path.join(step_dir, "posre_protein_20920.itp"),
            content,
        )
        self.assertTrue(
            os.path.isfile(os.path.join(stage, "posre_protein_20920.itp"))
        )
        self.assertTrue(
            os.path.isfile(os.path.join(stage, "posre_protein_4184.itp"))
        )


if __name__ == "__main__":
    unittest.main()
