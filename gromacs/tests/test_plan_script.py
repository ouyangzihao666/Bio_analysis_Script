"""``mdkit plan --script``: 可执行脚本的内容与真实运行一致性。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from mdkit.cli import main
from mdkit.planscript import _json_value

from tests.helpers import TempWorkspace, make_fake_gmx, with_fake_path


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MDP_DIR = os.path.join(REPO, "configs", "mdp")


class PlanScriptTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()
        self.ws.add_protein()
        self.fake_bin = make_fake_gmx()
        self.env = with_fake_path(self.fake_bin)
        self.env["PY"] = sys.executable
        self.workflow = self.ws.write(
            "workflow.yaml",
            "name: plan-script\nfailure_policy: continue\nlayout: per_step\n"
            "mdp_dir: %s\n"
            "steps:\n  - step: env_check\n  - step: protein_prep\n"
            '  - step: box\n    extra_args: "-nb cpu"\n'
            "  - step: solvate\n"
            "  - step: ions\n    params:\n      positive_ion: NA\n"
            "      negative_ion: CL\n"
            "  - step: em\n    params:\n"
            '      grompp_args: "-r {SYSTEM_DIR}/05_ions/'
            '{SYSTEM}_solv_ions.gro"\n' % MDP_DIR,
        )
        self.systems = self.ws.systems_yaml(
            "  - name: protA\n    protein:\n      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )

    def tearDown(self):
        self.ws.cleanup()

    def _plan(self, *extra):
        out = io.StringIO()
        with patch.dict(os.environ, self.env):
            with redirect_stdout(out):
                code = main(
                    ["plan", "-w", self.workflow, "-s", self.systems, *extra]
                )
        return code, out.getvalue()

    def test_script_has_sections_python_calls_and_commits(self):
        code, script = self._plan("--safe", "--script")
        self.assertEqual(code, 0)
        self.assertIn("# mdkit version:", script)
        self.assertIn("mkdir -p", script)
        self.assertIn('-m mdkit.call', script)
        self.assertIn("gmx pdb2gmx", script)
        self.assertIn("gmx grompp", script)
        self.assertIn("mv -f", script)
        self.assertIn("set -euo pipefail", script)
        self.assertIn("# 步骤 02_protein_prep", script)

    def test_non_safe_script_has_no_transaction_blocks(self):
        code, script = self._plan("--script")
        self.assertEqual(code, 0)
        self.assertNotIn("SAFE=", script)
        self.assertNotIn(".stage", script)
        self.assertNotIn("mv -f", script)
        self.assertNotIn("提交输出", script)

    def test_script_includes_passthrough_extra_args(self):
        code, script = self._plan("--script")
        self.assertEqual(code, 0)
        editconf = [
            line for line in script.splitlines() if "gmx editconf" in line
        ]
        self.assertTrue(editconf, script)
        self.assertIn("-nb cpu", editconf[0])

    def test_script_uses_human_readable_variables(self):
        code, script = self._plan("--script")
        self.assertEqual(code, 0)
        for expected in (
            'WORK_DIR="${WORK_DIR:-',
            'SYSTEM="${SYSTEM:-protA}"',
            'SYSTEM_DIR="$WORK_DIR/$SYSTEM"',
            'SYSTEM_SLOT="${SYSTEM_SLOT:-',
            'SLOT_ARGS="${SLOT_ARGS:-',
            'STEP_DIR="$SYSTEM_DIR"/',
            '"${STEP_DIR}/',
            '" ${SLOT_ARGS}',
        ):
            self.assertIn(expected, script)

    def test_commands_use_system_variable(self):
        code, script = self._plan("--script")
        self.assertEqual(code, 0)
        self.assertIn("${SYSTEM}_processed.gro", script)
        self.assertIn("${SYSTEM}_em", script)
        self.assertIn(
            '"${SYSTEM_DIR}/05_ions/${SYSTEM}_solv_ions.gro"',
            script,
        )
        self.assertNotIn("protA_processed.gro", script)
        self.assertNotIn("protA_em", script)

    def test_json_value_expands_tuples_and_system_name(self):
        mapped = _json_value(
            (
                "/tmp/run/protA/04_ligand_prep/protA_GMX.itp",
                [("POSRES", "/tmp/run/protA/04_ligand_prep/protA_posre.itp")],
            ),
            {
                "STEP_DIR": "/tmp/run/protA/04_ligand_prep",
                "SYSTEM_DIR": "/tmp/run/protA",
                "WORK_DIR": "/tmp/run",
            },
            "protA",
        )
        self.assertEqual(
            mapped,
            [
                "${STEP_DIR}/${SYSTEM}_GMX.itp",
                [["POSRES", "${STEP_DIR}/${SYSTEM}_posre.itp"]],
            ],
        )

    def test_safe_script_defaults_to_stage(self):
        code, script = self._plan("--safe", "--script")
        self.assertEqual(code, 0)
        self.assertIn("SAFE=1", script)
        self.assertIn('STAGE="$STEP_DIR/.stage"', script)
        self.assertIn("mv -f", script)

    def test_virtual_gate_pauses_generated_script(self):
        workflow = self.ws.write(
            "workflow_gate.yaml",
            "name: gate-script\nfailure_policy: continue\nlayout: per_step\n"
            "mdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "  - step: manual_check\n"
            "    virtual: true\n"
            '    params:\n      message: "请检查"\n'
            "  - step: box\n" % MDP_DIR,
        )
        out_dir = os.path.join(self.ws.root, "gate-scripts")
        out = io.StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(out):
            code = main(
                [
                    "plan",
                    "-w",
                    workflow,
                    "-s",
                    self.systems,
                    "--script-dir",
                    out_dir,
                ]
            )
        self.assertEqual(code, 0)
        script = os.path.join(out_dir, "protA.sh")
        run = subprocess.run(
            ["bash", script],
            cwd=REPO,
            env=self.env,
            input="\n",
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        self.assertIn("[虚拟门]", run.stdout)
        self.assertIn("请检查", run.stdout)

    def test_json_commands_include_passthrough_extra_args(self):
        code, out = self._plan("--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["mdkit_version"])
        self.assertNotIn("step_version", data["systems"][0]["steps"][0])
        self.assertNotIn("mdkit_version", data["systems"][0]["steps"][0])
        steps = data["systems"][0]["steps"]
        box = [s for s in steps if s["step"] == "box"][0]
        editconf = [c for c in box["commands"] if "editconf" in c]
        self.assertTrue(editconf)
        self.assertIn("-nb cpu", editconf[0])

    def test_script_dir_writes_executable_files(self):
        out_dir = os.path.join(self.ws.root, "scripts")
        code, _out = self._plan("--script-dir", out_dir)
        self.assertEqual(code, 0)
        script = os.path.join(out_dir, "protA.sh")
        self.assertTrue(os.path.isfile(script))
        self.assertTrue(os.access(script, os.X_OK))
        chk = subprocess.run(
            ["bash", "-n", script], capture_output=True, text=True
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_plan_writes_no_files(self):
        self._plan("--script")
        self.assertFalse(os.path.exists(os.path.join(self.ws.root, "result")))

    def test_generated_script_runs_end_to_end(self):
        out_dir = os.path.join(self.ws.root, "scripts")
        code, _out = self._plan("--script-dir", out_dir)
        self.assertEqual(code, 0)
        run = subprocess.run(
            ["bash", os.path.join(out_dir, "protA.sh")],
            cwd=REPO,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        run_dir = os.path.join(self.ws.root, "result", "protA")
        for rel in (
            "02_protein_prep/protA_processed.gro",
            "02_protein_prep/protA_topol.top",
            "03_box/protA_waterbox.gro",
            "04_solvate/protA_solv.gro",
            "04_solvate/protA_solv.top",
            "05_ions/protA_solv_ions.gro",
            "05_ions/ions.mdp",
            "06_em/minim.mdp",
            "06_em/protA_em.gro",
            "06_em/protA_em.tpr",
        ):
            self.assertTrue(
                os.path.isfile(os.path.join(run_dir, rel)), "缺少 %s" % rel
            )
        leftovers = [
            d
            for d, _dirs, _files in os.walk(run_dir)
            if os.path.basename(d) == ".stage"
        ]
        self.assertEqual(leftovers, [])

    def test_generated_safe_script_runs_end_to_end(self):
        out_dir = os.path.join(self.ws.root, "safe-scripts")
        code, _out = self._plan("--safe", "--script-dir", out_dir)
        self.assertEqual(code, 0)
        run = subprocess.run(
            ["bash", os.path.join(out_dir, "protA.sh")],
            cwd=REPO,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        run_dir = os.path.join(self.ws.root, "result", "protA")
        for rel in (
            "02_protein_prep/protA_processed.gro",
            "02_protein_prep/protA_topol.top",
            "06_em/protA_em.gro",
            "06_em/protA_em.tpr",
        ):
            self.assertTrue(
                os.path.isfile(os.path.join(run_dir, rel)), "缺少 %s" % rel
            )
        leftovers = [
            d
            for d, _dirs, _files in os.walk(run_dir)
            if os.path.basename(d) == ".stage"
        ]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
