"""Command assembly for simulation grompp/mdrun steps."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

from mdkit.steps.base import StepContext
from mdkit.steps.simulation import EmStep

from tests.helpers import TempWorkspace


class _Registry:
    def __init__(self, inputs):
        self.inputs = inputs

    def require(self, logical, for_step=None):
        return self.inputs[logical]

    def get(self, logical):
        return self.inputs.get(logical)


class _Cmd:
    def run_gmx(self, args, **kwargs):
        return {"returncode": 0}


class SimulationGromppArgsTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()
        self.addCleanup(self.ws.cleanup)
        self.em_dir = os.path.join(self.ws.root, "run", "protA", "06_em")
        self.stage = os.path.join(self.em_dir, ".stage")
        os.makedirs(self.stage)
        self.ions_dir = os.path.join(self.ws.root, "run", "protA", "05_ions")
        os.makedirs(self.ions_dir)
        self.ions_gro = os.path.join(self.ions_dir, "protA_solv_ions.gro")
        self.chain_gro = os.path.join(
            self.ws.root, "run", "protA", "04_em", "protA_em.gro"
        )
        os.makedirs(os.path.dirname(self.chain_gro))
        for path in (self.ions_gro, self.chain_gro):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("fake gro\n")

    def _ctx(self, step, params):
        return StepContext(
            system=SimpleNamespace(name="protA"),
            step=step,
            params=params,
            step_dir=self.em_dir,
            cwd=self.stage,
            registry=_Registry({
                "ions_gro": self.ions_gro,
                "ions_top": os.path.join(self.ions_dir, "protA_ions.top"),
                "em_gro": self.chain_gro,
            }),
            cmd=_Cmd(),
            log=SimpleNamespace(info=lambda *args, **kwargs: None),
            mdp_dir=self.ws.root,
            dry_run=True,
            run_dir=os.path.join(self.ws.root, "run"),
            chain_prev=True,
        )

    def test_grompp_args_replace_generated_option(self):
        step = EmStep()
        params = step.validate_params({
            "mdp": "minim",
            "grompp_args": "-r ../../05_ions/{system}_solv_ions.gro",
        })
        grompp, mdrun = step.build_commands(self._ctx(step, params))

        self.assertEqual(grompp[1][grompp[1].index("-c") + 1], self.chain_gro)
        self.assertEqual(grompp[1][grompp[1].index("-r") + 1], self.ions_gro)
        self.assertNotIn("-r", mdrun[1])

    def test_grompp_args_glob_expands_to_single_file(self):
        step = EmStep()
        params = step.validate_params({
            "mdp": "minim",
            "grompp_args": "-r ../../05_ions/*_solv_ions.gro",
        })
        grompp, _mdrun = step.build_commands(self._ctx(step, params))

        self.assertEqual(grompp[1][grompp[1].index("-r") + 1], self.ions_gro)

    def test_grompp_args_use_script_variable_names(self):
        step = EmStep()
        params = step.validate_params({
            "mdp": "minim",
            "grompp_args": (
                "-r {SYSTEM_DIR}/05_ions/{SYSTEM}_solv_ions.gro "
                "-c {STEP_DIR}/protA_em.gro "
                "-po {WORK_DIR}/em_pull.xvg"
            ),
        })
        grompp, _mdrun = step.build_commands(self._ctx(step, params))

        self.assertEqual(grompp[1][grompp[1].index("-r") + 1], self.ions_gro)
        self.assertEqual(
            grompp[1][grompp[1].index("-c") + 1],
            os.path.join(self.em_dir, "protA_em.gro"),
        )
        self.assertEqual(
            grompp[1][grompp[1].index("-po") + 1],
            os.path.join(self.ws.root, "run", "em_pull.xvg"),
        )


if __name__ == "__main__":
    unittest.main()
