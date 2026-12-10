"""Config parsing / validation unit tests."""

from __future__ import annotations

import os
import unittest

from mdkit.config import load_systems, load_workflow
from mdkit.exceptions import ConfigError
from mdkit.runner import effective_params
from mdkit.steps import load_builtin_steps, load_steps

from tests.helpers import TempWorkspace


WORKFLOW = """
name: test
failure_policy: continue
layout: per_step
steps:
  - step: env_check
  - step: protein_prep
    params:
      force_field: amber99sb-ildn
      water_model: tip3p
  - step: md
"""


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def test_workflow_ok(self):
        path = self.ws.write("workflow.yaml", WORKFLOW)
        wf = load_workflow(path)
        self.assertEqual(wf.name, "test")
        self.assertEqual([s.name for s in wf.steps], ["env_check", "protein_prep", "md"])
        self.assertEqual(wf.failure_policy, "continue")

    def test_bad_failure_policy(self):
        path = self.ws.write("workflow.yaml", WORKFLOW.replace("continue", "explode"))
        with self.assertRaises(ConfigError):
            load_workflow(path)

    def test_bad_layout(self):
        path = self.ws.write(
            "workflow.yaml", WORKFLOW.replace("per_step", "spiral")
        )
        with self.assertRaises(ConfigError):
            load_workflow(path)

    def test_stage_name_parsed(self):
        path = self.ws.write(
            "workflow.yaml",
            WORKFLOW.replace("layout: per_step", "layout: per_step\nstage_name: .work"),
        )
        wf = load_workflow(path)
        self.assertEqual(wf.stage_name, ".work")

    def test_stage_name_rejects_path(self):
        path = self.ws.write(
            "workflow.yaml",
            WORKFLOW.replace(
                "layout: per_step", "layout: per_step\nstage_name: /tmp/x"
            ),
        )
        with self.assertRaises(ConfigError):
            load_workflow(path)

    def test_step_level_extra_args(self):
        path = self.ws.write(
            "workflow.yaml",
            "name: t\n"
            "steps:\n"
            "  - step: em\n"
            "    extra_args: \"-ntomp 8 -nb cpu\"\n"
            "  - step: md\n"
            "    params:\n"
            "      extra_args: \"-gpu_id 1\"\n",
        )
        wf = load_workflow(path)
        self.assertEqual(
            wf.step_by_name("em").params["extra_args"], "-ntomp 8 -nb cpu"
        )
        # 步骤级 extra_args 优先于 params.extra_args
        path2 = self.ws.write(
            "workflow2.yaml",
            "name: t\n"
            "steps:\n"
            "  - step: md\n"
            "    extra_args: \"-gpu_id 0\"\n"
            "    params:\n"
            "      extra_args: \"-gpu_id 1\"\n",
        )
        wf2 = load_workflow(path2)
        self.assertEqual(wf2.step_by_name("md").params["extra_args"], "-gpu_id 0")

    def test_step_level_extra_args_must_be_string(self):
        path = self.ws.write(
            "workflow.yaml",
            "name: t\n"
            "steps:\n"
            "  - step: md\n"
            "    extra_args: [\"-nb\", \"cpu\"]\n",
        )
        with self.assertRaises(ConfigError):
            load_workflow(path)

    def test_extra_args_ignore_and_passthrough_steps(self):
        self.ws.add_protein("protein_A.pdb")
        wf_path = self.ws.write(
            "workflow.yaml",
            "name: t\n"
            "mdp_dir: %s\n"
            "steps:\n"
            "  - step: env_check\n"
            "    extra_args: \"-ignored 1\"\n"
            "  - step: box\n"
            "    extra_args: \"-noc\"\n"
            % os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "configs",
                "mdp",
            ),
        )
        systems_path = self.ws.write(
            "systems.yaml",
            "systems:\n"
            "  - name: a\n"
            "    protein: {file: inputs/protein_A.pdb}\n",
        )
        steps = load_steps(None)
        wf = load_workflow(wf_path)
        system = load_systems(systems_path).system_by_name("a")
        env = effective_params(wf, steps, system, wf.step_by_name("env_check"))
        # 忽略步骤：extra_args 被接受但不出现在有效参数里
        self.assertNotIn("extra_args", env)
        box = effective_params(wf, steps, system, wf.step_by_name("box"))
        # 透传步骤：extra_args 进入有效参数
        self.assertEqual(box["extra_args"], "-noc")

    def test_unknown_step_in_workflow(self):
        path = self.ws.write(
            "workflow.yaml",
            WORKFLOW.replace("env_check", "no_such_step"),
        )
        wf = load_workflow(path)
        from mdkit.runner import Runner

        class FakeCfg:
            systems = []
            path = self.ws.write("systems.yaml", "systems:\n")

        with self.assertRaises(ConfigError):
            Runner(wf, FakeCfg(), "/tmp/x", log=None)

    def test_override_for_unknown_step_is_ignored(self):
        self.ws.add_protein()
        wf = load_workflow(self.ws.write("workflow.yaml", WORKFLOW))
        syscfg = load_systems(
            self.ws.systems_yaml(
                "  - name: prot\n    protein:\n      file: inputs/protein_A.pdb\n"
                "    ligands: []\n"
                "    overrides:\n      hbond: {target_group: Protein}\n"
            )
        )
        from mdkit.runner import Runner

        # 不应抛错：hbond 不在当前工作流中，只警告后忽略。
        Runner(wf, syscfg, "/tmp/x", log=None)

    def test_systems_ok_protein_only(self):
        self.ws.add_protein()
        path = self.ws.systems_yaml(
            "  - name: prot\n    protein:\n      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )
        cfg = load_systems(path)
        self.assertEqual(len(cfg.systems), 1)
        self.assertFalse(cfg.systems[0].has_ligands)

    def test_systems_multiligand_multimer(self):
        self.ws.add_protein("a.pdb")
        self.ws.add_protein("b.pdb")
        self.ws.add_ligand("l1.sdf")
        self.ws.add_ligand("l2.sdf")
        path = self.ws.systems_yaml(
            "  - name: complex\n"
            "    protein:\n      chains:\n        - inputs/a.pdb\n"
            "        - inputs/b.pdb\n"
            "    ligands:\n"
            "      - name: L1\n        file: inputs/l1.sdf\n        charge: 0\n"
            "      - name: L2\n        file: inputs/l2.sdf\n        charge: -1\n"
        )
        cfg = load_systems(path)
        system = cfg.systems[0]
        self.assertTrue(system.protein.is_multimer)
        self.assertEqual(len(system.ligands), 2)
        self.assertEqual(system.ligands[1].charge, -1)
        self.assertEqual(system.ligands[1].gmx_name, "L2")

    def test_count_field_rejected(self):
        self.ws.add_protein("a.pdb")
        self.ws.add_ligand("l1.sdf")
        path = self.ws.systems_yaml(
            "  - name: complex\n"
            "    protein:\n      file: inputs/a.pdb\n"
            "    ligands:\n"
            "      - name: L1\n        file: inputs/l1.sdf\n        charge: 0\n"
            "        count: 2\n"
        )
        with self.assertRaises(ConfigError):
            load_systems(path)

    def test_complex_block_and_same_name_ligands(self):
        self.ws.write(
            "inputs/complex.pdb",
            "ATOM      1  CA  ALA A   1       1.000   1.000   1.000  1.00  0.00           C\n"
            "HETATM    2  C1  UNK A 501       2.000   2.000   2.000  1.00  0.00           C\n"
            "HETATM    3  C1  UNK A 502       3.000   3.000   3.000  1.00  0.00           C\n"
            "END\n",
        )
        path = self.ws.systems_yaml(
            "  - name: comp\n"
            "    complex:\n"
            "      file: inputs/complex.pdb\n"
            "      ligands:\n"
            "        - {name: UNK, charge: 0}\n"
            "        - {name: UNK, charge: 0}\n"
        )
        cfg = load_systems(path)
        system = cfg.systems[0]
        self.assertEqual(
            [lig.name for lig in system.ligands], ["UNK_501", "UNK_502"]
        )
        self.assertEqual([lig.gmx_name for lig in system.ligands], ["UNK", "UNK"])
        self.assertTrue(all(lig.from_complex for lig in system.ligands))

    def test_complex_block_count_mismatch_rejected(self):
        self.ws.write(
            "inputs/complex.pdb",
            "ATOM      1  CA  ALA A   1       1.000   1.000   1.000  1.00  0.00           C\n"
            "HETATM    2  C1  UNK A 501       2.000   2.000   2.000  1.00  0.00           C\n"
            "END\n",
        )
        path = self.ws.systems_yaml(
            "  - name: comp\n"
            "    complex:\n"
            "      file: inputs/complex.pdb\n"
            "      ligands:\n"
            "        - {name: UNK, charge: 0}\n"
            "        - {name: UNK, charge: 0}\n"
        )
        with self.assertRaises(ConfigError):
            load_systems(path)

    def test_system_name_with_slash_rejected(self):
        path = self.ws.write(
            "systems.yaml",
            "systems:\n  - name: a/b\n    protein:\n      file: x.pdb\n",
        )
        with self.assertRaises(ConfigError):
            load_systems(path)

    def test_manual_ligand_requires_itp_gro(self):
        path = self.ws.write(
            "systems.yaml",
            "systems:\n  - name: c\n    protein:\n      file: x.pdb\n"
            "    ligands:\n      - name: M\n        method: manual\n        file: y.sdf\n",
        )
        with self.assertRaises(ConfigError):
            load_systems(path)

    def test_effective_params_merge_and_on_failure(self):
        self.ws.add_protein()
        wf = load_workflow(self.ws.write("workflow.yaml", WORKFLOW))
        syscfg = load_systems(
            self.ws.systems_yaml(
                "  - name: prot\n    protein:\n      file: inputs/protein_A.pdb\n"
                "    ligands: []\n"
                "    overrides:\n      md:\n        nt: 4\n"
            )
        )
        steps = load_steps()
        spec = wf.step_by_name("md")
        params = effective_params(wf, steps, syscfg.systems[0], spec)
        self.assertEqual(params["nt"], 4)
        self.assertEqual(params["on_failure"], "auto")

    def test_unknown_param_rejected(self):
        self.ws.add_protein()
        wf = load_workflow(
            self.ws.write(
                "workflow.yaml",
                WORKFLOW.replace(
                    "  - step: md",
                    "  - step: md\n    params:\n      bogus_param: 1",
                ),
            )
        )
        syscfg = load_systems(
            self.ws.systems_yaml(
                "  - name: prot\n    protein:\n      file: inputs/protein_A.pdb\n"
                "    ligands: []\n"
            )
        )
        steps = load_steps()
        with self.assertRaises(ConfigError):
            effective_params(wf, steps, syscfg.systems[0], wf.step_by_name("md"))

    def test_virtual_gate_does_not_renumber(self):
        path = self.ws.write(
            "workflow.yaml",
            "name: test\nsteps:\n"
            "  - step: npt\n"
            "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
            "  - step: md\n",
        )
        wf = load_workflow(path)
        self.assertEqual(wf.step_keys(), ["01_npt", "02_md"])
        self.assertEqual([s.key for s in wf.steps], ["01_npt", None, "02_md"])
        self.assertEqual(wf.virtual_gates()[0].gate_ref, "manual_check#5")

    def test_virtual_gate_id_unique(self):
        path = self.ws.write(
            "workflow.yaml",
            "name: test\nsteps:\n"
            "  - step: manual_check\n    virtual: true\n    gate_id: 3\n"
            "  - step: manual_check\n    virtual: true\n    gate_id: 3\n"
            "  - step: md\n",
        )
        with self.assertRaises(ConfigError):
            load_workflow(path)

    def test_virtual_gate_auto_assign_ids(self):
        path = self.ws.write(
            "workflow.yaml",
            "name: test\nsteps:\n"
            "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
            "  - step: manual_check\n    virtual: true\n"
            "  - step: manual_check\n    virtual: true\n"
            "  - step: md\n",
        )
        wf = load_workflow(path)
        self.assertEqual(
            [g.gate_ref for g in wf.virtual_gates()],
            ["manual_check#5", "manual_check#1", "manual_check#2"],
        )


class StepLoadingTests(unittest.TestCase):
    """load_steps 缓存与 sys.modules 注册：重复调用不应重新 exec。"""

    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def test_repeated_load_returns_same_instances(self):
        first = load_steps(None)
        second = load_steps(None)
        self.assertIs(first["em"], second["em"])

    def test_builtin_modules_registered_in_sys_modules(self):
        import sys

        load_steps(None)
        # em/nvt/npt/md 的实现位于 simulation 模块
        self.assertIn("mdkit.steps.simulation", sys.modules)
        self.assertIn("mdkit.steps.box", sys.modules)

    def test_external_step_cached_and_registered(self):
        import sys

        steps_dir = os.path.join(self.ws.root, "ext_steps")
        os.makedirs(steps_dir)
        with open(os.path.join(steps_dir, "my_step.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from mdkit.steps.base import Step\n"
                "class MyStep(Step):\n"
                "    name = 'my_step'\n"
                "    version = '26.0812.1'\n"
                "    outputs = [('x', 'x.txt', False)]\n"
            )
        first = load_steps(steps_dir)
        second = load_steps(steps_dir)
        self.assertIs(first["my_step"], second["my_step"])
        self.assertIn("mdkit_external_my_step", sys.modules)

    def test_external_merge_does_not_pollute_builtin_cache(self):
        steps_dir = os.path.join(self.ws.root, "ext_steps2")
        os.makedirs(steps_dir)
        with open(os.path.join(steps_dir, "other.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from mdkit.steps.base import Step\n"
                "class OtherStep(Step):\n"
                "    name = 'other_step'\n"
                "    version = '26.0812.1'\n"
                "    outputs = [('y', 'y.txt', False)]\n"
            )
        load_steps(steps_dir)
        self.assertNotIn("other_step", load_builtin_steps())
        self.assertNotIn("other_step", load_steps(None))

    def test_external_step_overrides_same_name_builtin(self):
        steps_dir = os.path.join(self.ws.root, "override_steps")
        os.makedirs(steps_dir)
        with open(
            os.path.join(steps_dir, "protein_posre.py"), "w", encoding="utf-8"
        ) as fh:
            fh.write(
                "from mdkit.steps.base import Step\n"
                "class ExternalProteinPosre(Step):\n"
                "    name = 'protein_posre'\n"
                "    version = '2.1'\n"
            )
        merged = load_steps(steps_dir)
        builtin = load_builtin_steps()
        self.assertEqual(
            type(merged["protein_posre"]).__module__,
            "mdkit_external_protein_posre",
        )
        self.assertEqual(
            type(builtin["protein_posre"]).__module__,
            "mdkit.steps.protein_posre",
        )


if __name__ == "__main__":
    unittest.main()
