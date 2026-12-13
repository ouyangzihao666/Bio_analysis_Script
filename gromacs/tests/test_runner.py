"""Runner integration tests using a fake gmx."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from mdkit import runner as runner_mod
from mdkit.config import load_systems, load_workflow
from mdkit.monitor import RunState
from mdkit.progress import step_progress
from mdkit.runner import (
    Runner,
    _key_name,
    _resolve_step_key,
    cmd_clean,
    cmd_retry,
    cmd_skip,
    registry_root_dir,
    system_dir_for,
)

from tests.helpers import TempWorkspace, make_fake_gmx, with_fake_path


def _mdp_dir():
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "configs",
        "mdp",
    )


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()
        self.ws.add_protein()
        self.ws.add_protein("protein_B.pdb")
        self.fake_bin = make_fake_gmx()
        self.env = with_fake_path(self.fake_bin)
        self.workflow_path = self.ws.write(
            "workflow.yaml",
            """name: test-protein
failure_policy: continue
layout: per_step
mdp_dir: %s
steps:
  - step: env_check
  - step: protein_prep
  - step: box
  - step: solvate
  - step: ions
    params:
      positive_ion: NA
      negative_ion: CL
  - step: em
  - step: nvt
  - step: npt
  - step: md
  - step: index
  - step: traj_correct
"""
            % _mdp_dir(),
        )

    def tearDown(self):
        self.ws.cleanup()

    def _systems(self, block):
        return self.ws.systems_yaml(block)

    def _run(self, systems_path, **kw):
        workflow = load_workflow(self.workflow_path)
        systems_cfg = load_systems(systems_path)
        work_dir = systems_cfg.resolve_work_dir()
        runner = Runner(workflow, systems_cfg, work_dir, log=None, **kw)
        with patch.dict(os.environ, self.env):
            return runner.run(), RunState(work_dir).load()

    def _one_system(self):
        return self._systems(
            "  - name: protA\n    protein:\n      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
        )

    def _chain_workflow(self):
        """在工作流里插入第二次 em，构成 steep→cg 链式输入。"""
        with open(self.workflow_path, encoding="utf-8") as fh:
            text = fh.read()
        self.ws.write(
            "workflow.yaml",
            text.replace("  - step: nvt", "  - step: em\n  - step: nvt"),
        )

    @staticmethod
    def _grompp_arg(commands, flag):
        """从记录的 gmx 命令串里取 grompp 的某个参数值。"""
        line = [c for c in commands if "grompp" in c][0]
        parts = line.split()
        return parts[parts.index(flag) + 1]

    def test_full_run_and_skip_on_second_run(self):
        systems_path = self._one_system()
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        sys_entry = data["systems"]["protA"]
        self.assertEqual(sys_entry["status"], "done")
        for key in (
            "01_env_check", "02_protein_prep", "03_box", "04_solvate",
            "05_ions", "06_em", "07_nvt", "08_npt", "09_md", "10_index",
            "11_traj_correct",
        ):
            self.assertEqual(sys_entry["steps"][key]["status"], "done", key)
        run_dir = os.path.join(self.ws.root, "result")
        self.assertTrue(
            os.path.isfile(
                os.path.join(run_dir, "protA", "09_md", "protA_md.xtc")
            )
        )
        self.assertTrue(
            os.path.isfile(
                os.path.join(
                    run_dir, "protA", "11_traj_correct", "protA_md_corrected.xtc"
                )
            )
        )
        md_gro = os.path.join(run_dir, "protA", "09_md", "protA_md.gro")
        before = os.path.getmtime(md_gro)
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(os.path.getmtime(md_gro), before)
        self.assertEqual(data2["systems"]["protA"]["status"], "done")

    def test_default_run_does_not_use_stage(self):
        systems_path = self._one_system()
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        commands = data["systems"]["protA"]["steps"]["06_em"]["commands"]
        self.assertFalse(any("/.stage/" in command for command in commands))
        self.assertTrue(
            all(
                not os.path.isdir(
                    os.path.join(
                        self.ws.root,
                        "result",
                        "protA",
                        key,
                        ".stage",
                    )
                )
                for key in ("03_box", "06_em", "09_md")
            )
        )

    def test_safe_run_uses_stage_paths(self):
        systems_path = self._one_system()
        code, data = self._run(systems_path, safe=True)
        self.assertEqual(code, 0)
        commands = data["systems"]["protA"]["steps"]["06_em"]["commands"]
        self.assertTrue(any("/.stage/" in command for command in commands))

    def test_execution_resource_change_does_not_recompute(self):
        """放行前后换槽位，已完成步骤应继续命中签名缓存。"""
        with open(self.workflow_path, encoding="utf-8") as fh:
            workflow_text = fh.read()
        self.ws.write(
            "workflow.yaml",
            workflow_text.replace(
                "  - step: md",
                "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
                "  - step: md",
            ),
        )
        resource_args = (
            "    overrides:\n"
            "      em:\n"
            "        extra_args: -ntmpi 1 -ntomp 8 -gpu_id 0 -pinoffset 0\n"
            "      nvt:\n"
            "        extra_args: -ntmpi 1 -ntomp 8 -gpu_id 0 -pinoffset 0\n"
            "      npt:\n"
            "        extra_args: -ntmpi 1 -ntomp 8 -gpu_id 0 -pinoffset 0\n"
            "      md:\n"
            "        extra_args: -ntmpi 1 -ntomp 8 -gpu_id 0 -pinoffset 0\n"
        )
        systems_path = self._systems(
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
            + resource_args
        )
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        self.assertEqual(data["systems"]["protA"]["status"], "paused")
        self.assertEqual(
            data["systems"]["protA"]["gates"]["manual_check#5"], "pending"
        )
        run_dir = os.path.join(self.ws.root, "result")
        em_gro = data["systems"]["protA"]["steps"]["06_em"]["outputs"]["em_gro"]["path"]
        nvt_gro = data["systems"]["protA"]["steps"]["07_nvt"]["outputs"]["nvt_gro"]["path"]
        npt_gro = data["systems"]["protA"]["steps"]["08_npt"]["outputs"]["npt_gro"]["path"]
        before = (
            os.path.getmtime(em_gro),
            os.path.getmtime(nvt_gro),
            os.path.getmtime(npt_gro),
        )
        cmd_skip(run_dir, "protA", "manual_check#5", reason="确认无误")

        self.ws.write(
            "systems.yaml",
            "work_dir: ./result\n"
            "systems:\n"
            "  - name: protA\n"
            "    protein:\n"
            "      file: inputs/protein_A.pdb\n"
            "    ligands: []\n"
            + resource_args.replace("gpu_id 0", "gpu_id 1").replace(
                "pinoffset 0", "pinoffset 64"
            ),
        )
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(data2["systems"]["protA"]["status"], "done")
        self.assertEqual(
            (
                os.path.getmtime(em_gro),
                os.path.getmtime(nvt_gro),
                os.path.getmtime(npt_gro),
            ),
            before,
        )
        self.assertEqual(data2["systems"]["protA"]["steps"]["09_md"]["status"], "done")

    def test_chained_step_second_run_does_not_recompute(self):
        """同名步骤链式输入：重跑必须解析到上一个出现，不得误判失效重算。"""
        self._chain_workflow()
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        steps = data["systems"]["protA"]["steps"]
        self.assertEqual(steps["07_em"]["status"], "done")
        # 第二次 em 的起点必须是第一次 em 的产物，而不是它自己。
        self.assertEqual(
            self._grompp_arg(steps["07_em"]["commands"], "-c"),
            os.path.join(run_dir, "protA", "06_em", "protA_em.gro"),
        )
        chain_gro = os.path.join(run_dir, "protA", "07_em", "protA_em.gro")
        nvt_gro = os.path.join(run_dir, "protA", "08_nvt", "protA_nvt.gro")
        before = (os.path.getmtime(chain_gro), os.path.getmtime(nvt_gro))
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        steps2 = data2["systems"]["protA"]["steps"]
        for key in ("06_em", "07_em", "08_nvt", "09_npt", "10_md"):
            self.assertEqual(steps2[key]["status"], "done", key)
        self.assertEqual(
            (os.path.getmtime(chain_gro), os.path.getmtime(nvt_gro)), before
        )

    def test_skip_real_step_sticks(self):
        """skip 过的真实步骤视为已满足：不再执行，且产物记录不被清空。"""
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        em_gro = data["systems"]["protA"]["steps"]["06_em"]["outputs"]["em_gro"]["path"]
        before = os.path.getmtime(em_gro)
        cmd_skip(run_dir, "protA", "06_em", reason="手工确认")
        st = RunState(run_dir).load()["systems"]["protA"]["steps"]["06_em"]
        self.assertEqual(st["status"], "skipped")
        # 不带 --output 时不得清空原有产物记录，否则下游解析不到输入。
        self.assertIn("em_gro", st["outputs"])
        self.assertTrue(st["released"])
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        steps2 = data2["systems"]["protA"]["steps"]
        self.assertEqual(steps2["06_em"]["status"], "skipped")
        self.assertEqual(os.path.getmtime(em_gro), before)
        self.assertEqual(steps2["07_nvt"]["status"], "done")
        self.assertEqual(steps2["11_traj_correct"]["status"], "done")

    def test_from_step_resolves_previous_occurrence(self):
        """--from 续跑时链式输入仍解析到上一个同名步骤的产物。"""
        self._chain_workflow()
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        cmd_retry(run_dir, "protA", "07_em")
        code2, data2 = self._run(systems_path, from_step="07_em")
        self.assertEqual(code2, 0)
        self.assertEqual(
            self._grompp_arg(
                data2["systems"]["protA"]["steps"]["07_em"]["commands"], "-c"
            ),
            os.path.join(run_dir, "protA", "06_em", "protA_em.gro"),
        )

    def test_resume_defaults_to_interrupted_md_and_uses_checkpoint(self):
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        state = RunState(run_dir)
        payload = state.load()
        md_state = payload["systems"]["protA"]["steps"]["09_md"]
        md_state["status"] = "interrupted"
        md_state["outputs"] = {}
        payload["systems"]["protA"]["status"] = "interrupted"
        state.save(payload)
        stage = os.path.join(run_dir, "protA", "09_md", ".stage")
        os.makedirs(stage, exist_ok=True)
        with open(os.path.join(stage, "protA_md.cpt"), "w") as fh:
            fh.write("checkpoint\n")

        code2, data2 = self._run(systems_path, resume=True)
        self.assertEqual(code2, 0)
        commands = data2["systems"]["protA"]["steps"]["09_md"]["commands"]
        mdrun = [cmd for cmd in commands if "gmx mdrun" in cmd][0]
        self.assertIn("-cpi", mdrun)
        self.assertFalse(
            os.path.isdir(os.path.join(run_dir, "protA", "09_md", ".resume"))
        )

    def test_resume_cli_command(self):
        from mdkit.cli import main

        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, _data = self._run(systems_path)
        self.assertEqual(code, 0)
        state = RunState(run_dir)
        payload = state.load()
        payload["systems"]["protA"]["steps"]["09_md"]["status"] = "interrupted"
        payload["systems"]["protA"]["status"] = "interrupted"
        state.save(payload)
        stage = os.path.join(run_dir, "protA", "09_md", ".stage")
        os.makedirs(stage, exist_ok=True)
        with open(os.path.join(stage, "protA_md.cpt"), "w") as fh:
            fh.write("checkpoint\n")
        with patch.dict(os.environ, self.env), redirect_stdout(StringIO()):
            code2 = main(
                ["resume", "-w", self.workflow_path, "-s", systems_path]
            )
        self.assertEqual(code2, 0)
        data2 = RunState(run_dir).load()
        md_cmds = data2["systems"]["protA"]["steps"]["09_md"]["commands"]
        self.assertTrue(any("-cpi" in cmd for cmd in md_cmds))

    def test_resume_ignores_incompatible_checkpoint(self):
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, _data = self._run(systems_path)
        self.assertEqual(code, 0)
        state = RunState(run_dir)
        payload = state.load()
        md_state = payload["systems"]["protA"]["steps"]["09_md"]
        md_state["status"] = "interrupted"
        md_state["outputs"] = {}
        md_state["running_signature"] = "different-signature"
        payload["systems"]["protA"]["status"] = "interrupted"
        state.save(payload)
        stage = os.path.join(run_dir, "protA", "09_md", ".stage")
        os.makedirs(stage, exist_ok=True)
        with open(os.path.join(stage, "protA_md.cpt"), "w") as fh:
            fh.write("checkpoint\n")

        code2, data2 = self._run(systems_path, resume=True)
        self.assertEqual(code2, 0)
        md_cmds = data2["systems"]["protA"]["steps"]["09_md"]["commands"]
        self.assertFalse(any("-cpi" in cmd for cmd in md_cmds))

    def test_upstream_failure_skipped_steps_still_rerun(self):
        """失败级联产生的 skipped 不是人工放行，重跑时必须重新执行。"""
        systems_path = self._one_system()
        with patch.dict(os.environ, {**self.env, "FAKE_GMX_FAIL": "mdrun"}):
            code, data = self._run(systems_path)
        self.assertEqual(code, 2)
        steps = data["systems"]["protA"]["steps"]
        self.assertEqual(steps["10_index"]["status"], "skipped")
        self.assertFalse(steps["10_index"].get("released"))
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        steps2 = data2["systems"]["protA"]["steps"]
        for key in ("09_md", "10_index", "11_traj_correct"):
            self.assertEqual(steps2[key]["status"], "done", key)

    def test_rendered_mdp_lands_in_step_dir(self):
        """渲染后的 mdp 落在步骤目录并登记为输出，grompp 直接读它。"""
        systems_path = self._one_system()
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        run_dir = os.path.join(self.ws.root, "result")
        em_dir = os.path.join(run_dir, "protA", "06_em")
        mdp = os.path.join(em_dir, "minim.mdp")
        self.assertTrue(os.path.isfile(mdp), "渲染的 mdp 未落到步骤目录")
        outputs = data["systems"]["protA"]["steps"]["06_em"]["outputs"]
        self.assertIn("mdp", outputs)
        self.assertEqual(outputs["mdp"]["path"], mdp)
        self.assertGreater(outputs["mdp"]["size"], 0)
        # 步骤目录里必须留下 mdp，而不是随 stage 一起被清掉
        self.assertFalse(os.path.isdir(os.path.join(em_dir, ".stage")))
        with open(mdp, encoding="utf-8") as fh:
            self.assertIn("nsteps", fh.read())
        # grompp -f 指向步骤目录下的 mdp（不是 .stage）
        grompp = [
            c for c in data["systems"]["protA"]["steps"]["06_em"]["commands"]
            if "grompp" in c
        ][0]
        self.assertIn(mdp, grompp)

    def test_mdp_overrides_reach_rendered_file(self):
        """mdp_overrides 真正写进步骤目录里的 mdp。"""
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: em",
                "  - step: em\n    params:\n      mdp_overrides:\n        nsteps: 777",
            ),
        )
        systems_path = self._one_system()
        code, _data = self._run(systems_path)
        self.assertEqual(code, 0)
        mdp = os.path.join(self.ws.root, "result", "protA", "06_em", "minim.mdp")
        with open(mdp, encoding="utf-8") as fh:
            lines = [line.strip() for line in fh.read().splitlines()]
        self.assertIn("nsteps = 777", lines)

    def test_mdp_param_change_reruns_step(self):
        systems_path = self._one_system()
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        old_sig = data["systems"]["protA"]["steps"]["06_em"]["signature"]
        # Change an em mdp parameter -> signature changes -> rerun.
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: em",
                "  - step: em\n    params:\n      mdp_overrides:\n        nsteps: 1000",
            ),
        )
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        new_sig = data2["systems"]["protA"]["steps"]["06_em"]["signature"]
        self.assertNotEqual(new_sig, old_sig)
        self.assertEqual(data2["systems"]["protA"]["steps"]["06_em"]["status"], "done")

    def test_mdrun_failure_then_retry(self):
        systems_path = self._one_system()
        with patch.dict(os.environ, {**self.env, "FAKE_GMX_FAIL": "mdrun"}):
            code, data = self._run(systems_path)
        self.assertEqual(code, 2)
        steps = data["systems"]["protA"]["steps"]
        self.assertEqual(steps["09_md"]["status"], "failed")
        self.assertEqual(steps["10_index"]["status"], "skipped")
        self.assertEqual(data["systems"]["protA"]["status"], "failed")
        run_dir = os.path.join(self.ws.root, "result")
        cmd_retry(run_dir, "protA", "md")
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(data2["systems"]["protA"]["status"], "done")
        self.assertEqual(data2["systems"]["protA"]["steps"]["09_md"]["status"], "done")

    def test_mdrun_live_tee_reports_remaining_time(self):
        systems_path = self._one_system()
        workflow = load_workflow(self.workflow_path)
        systems_cfg = load_systems(systems_path)
        work_dir = systems_cfg.resolve_work_dir()
        env = {**self.env, "FAKE_GMX_SLOW_MD": "1"}
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mdkit",
                "run",
                "-w",
                self.workflow_path,
                "-s",
                systems_path,
            ],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            stage_out = os.path.join(
                work_dir,
                "protA",
                "09_md",
                "protA_md.mdrun.out",
            )
            deadline = time.time() + 30
            while time.time() < deadline and not os.path.isfile(stage_out):
                time.sleep(0.1)
            self.assertTrue(
                os.path.isfile(stage_out), "mdrun tee 文件未生成: %s" % stage_out
            )
            # tee 文件在 CommandRunner 打开时即存在，第一条进度要等子进程
            # 启动后才写入（实测 20-35ms 的空窗）；只等文件存在会读到空内容。
            content = ""
            while time.time() < deadline:
                try:
                    with open(stage_out, encoding="utf-8") as fh:
                        content = fh.read()
                except OSError:
                    content = ""
                if "remaining wall clock time" in content:
                    break
                time.sleep(0.05)
            self.assertIn("remaining wall clock time", content)

            prog = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                prog = step_progress(workflow, work_dir, "protA", "md")
                if prog and prog.get("remaining"):
                    break
                time.sleep(0.1)
            self.assertIsNotNone(prog, "step_progress 未返回 remaining")
            self.assertIn("remaining wall clock time", prog["remaining"])
            self.assertIn("step 100", prog["remaining"])
        finally:
            rc = proc.wait(timeout=60)
        self.assertEqual(rc, 0, "mdkit run 子进程非零退出: %s" % rc)

    def test_manual_check_pause_and_skip(self):
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: md",
                "  - step: manual_check\n    params:\n      message: 请确认\n"
                "  - step: md",
            ),
        )
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        # First pass stops at manual_check (awaiting), which is not a failure.
        self.assertEqual(code, 0)
        steps = data["systems"]["protA"]["steps"]
        self.assertEqual(steps["09_manual_check"]["status"], "awaiting_input")
        self.assertEqual(data["systems"]["protA"]["status"], "paused")
        cmd_skip(run_dir, "protA", "manual_check", reason="确认无误")
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(data2["systems"]["protA"]["steps"]["09_manual_check"]["status"], "skipped")
        self.assertEqual(data2["systems"]["protA"]["steps"]["10_md"]["status"], "done")

    def test_virtual_manual_check_gate(self):
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: md",
                "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
                "    params:\n      message: 请确认\n"
                "  - step: md",
            ),
        )
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        sys_entry = data["systems"]["protA"]
        self.assertEqual(sys_entry["status"], "paused")
        # 虚拟门不进 steps，也不重排后续编号（md 仍是 09_md）
        self.assertNotIn("manual_check", sys_entry["steps"])
        self.assertIn("09_md", sys_entry["steps"])
        self.assertNotIn("10_md", sys_entry["steps"])
        self.assertEqual(sys_entry["gates"]["manual_check#5"], "pending")
        self.assertFalse(
            os.path.isdir(os.path.join(run_dir, "protA", "10_manual_check"))
        )
        self.assertFalse(
            os.path.isdir(os.path.join(run_dir, "protA", "09_manual_check"))
        )
        cmd_skip(run_dir, "protA", "manual_check#5", reason="确认无误")
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        sys_entry2 = data2["systems"]["protA"]
        self.assertEqual(sys_entry2["status"], "done")
        self.assertEqual(sys_entry2["gates"]["manual_check#5"], "released")
        self.assertEqual(sys_entry2["steps"]["09_md"]["status"], "done")
        self.assertNotIn("10_md", sys_entry2["steps"])

    def test_retry_rearms_gate_before_it(self):
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: md",
                "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
                "  - step: md",
            ),
        )
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        cmd_skip(run_dir, "protA", "manual_check#5", reason="确认")
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(data2["systems"]["protA"]["gates"]["manual_check#5"], "released")
        # 重跑门之后的步骤（md）→ 门保持 released
        cmd_retry(run_dir, "protA", "md")
        data3 = RunState(run_dir).load()
        self.assertEqual(data3["systems"]["protA"]["gates"]["manual_check#5"], "released")
        # 重跑门之前的步骤（em）→ 门自动重新设防
        cmd_retry(run_dir, "protA", "em")
        data4 = RunState(run_dir).load()
        self.assertEqual(data4["systems"]["protA"]["gates"]["manual_check#5"], "pending")

    def test_rollback_and_clean(self):
        systems_path = self._one_system()
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        run_dir = os.path.join(self.ws.root, "result")
        md_dir = os.path.join(run_dir, "protA", "09_md")
        tpr = os.path.join(md_dir, "protA_md.tpr")
        self.assertTrue(os.path.isfile(tpr))
        cmd_retry(run_dir, "protA", "md")
        result = cmd_clean(run_dir, "protA", from_step="md", yes=True)
        self.assertFalse(os.path.isfile(tpr))
        self.assertTrue(result["confirmed"])

    def test_clean_from_gate(self):
        self.ws.write(
            "workflow.yaml",
            open(self.workflow_path, encoding="utf-8").read().replace(
                "  - step: md",
                "  - step: manual_check\n    virtual: true\n    gate_id: 5\n"
                "  - step: md",
            ),
        )
        systems_path = self._one_system()
        run_dir = os.path.join(self.ws.root, "result")
        code, data = self._run(systems_path)
        self.assertEqual(code, 0)
        cmd_skip(run_dir, "protA", "manual_check#5", reason="确认")
        code2, data2 = self._run(systems_path)
        self.assertEqual(code2, 0)
        self.assertEqual(data2["systems"]["protA"]["status"], "done")
        md_dir = os.path.join(run_dir, "protA", "09_md")
        tpr = os.path.join(md_dir, "protA_md.tpr")
        self.assertTrue(os.path.isfile(tpr))
        # 以虚拟门为清理起点：清理门之后的步骤，编号不重排，门状态保持不变。
        result = cmd_clean(run_dir, "protA", from_step="manual_check#5", yes=True)
        self.assertFalse(os.path.isfile(tpr))
        self.assertTrue(result["confirmed"])
        data3 = RunState(run_dir).load()
        sys_entry = data3["systems"]["protA"]
        self.assertEqual(sys_entry["gates"]["manual_check#5"], "released")
        self.assertNotIn("10_md", sys_entry["steps"])
        # 门之后的步骤目录已清，重跑会重建 md 且编号仍为 09_md。
        code3, data4 = self._run(systems_path)
        self.assertEqual(code3, 0)
        self.assertTrue(os.path.isfile(tpr))
        self.assertEqual(data4["systems"]["protA"]["steps"]["09_md"]["status"], "done")
        self.assertEqual(data4["systems"]["protA"]["gates"]["manual_check#5"], "released")

    def test_plan_does_not_create_dirs(self):
        from mdkit.cli import main

        systems_path = self._one_system()
        out = StringIO()
        with patch.dict(os.environ, self.env):
            with redirect_stdout(out):
                code = main(
                    [
                        "plan",
                        "-w",
                        self.workflow_path,
                        "-s",
                        systems_path,
                    ]
                )
        self.assertEqual(code, 0)
        self.assertFalse(
            os.path.exists(os.path.join(self.ws.root, "result"))
        )


class _FakeRegistry:
    def require_structure(self, *a, **k):
        return "inputs/protein_A.pdb"

    def require_top(self, *a, **k):
        return "fake.top"

    def require(self, *a, **k):
        return "fake.gro"

    def register_output(self, logical, rel):
        return rel


class _FakeCmd:
    def __init__(self):
        self.calls = []

    def run_gmx(self, args, **kw):
        self.calls.append(args)
        return 0

    def run(self, argv, **kw):
        self.calls.append(argv)
        return 0


class StepKeyResolutionTests(unittest.TestCase):
    """步骤键解析：两位与三位编号都要能按名称 / 名称#N 定位。"""

    def test_key_name_strips_numeric_prefix(self):
        self.assertEqual(_key_name("08_em"), "em")
        self.assertEqual(_key_name("100_em"), "em")
        self.assertEqual(_key_name("em"), "em")
        # 名称本身含下划线但前缀不是数字：原样返回
        self.assertEqual(_key_name("manual_check"), "manual_check")

    def test_resolve_by_name_and_occurrence(self):
        steps = {"%02d_em" % i: {} for i in range(1, 100)}
        steps["100_em"] = {}
        steps["101_em"] = {}
        self.assertEqual(_resolve_step_key(steps, "em"), "01_em")
        self.assertEqual(_resolve_step_key(steps, "em#2"), "02_em")
        # 三位数编号：此前 key[:2].isdigit() 判断会失效
        self.assertEqual(_resolve_step_key(steps, "em#101"), "101_em")
        self.assertEqual(_resolve_step_key(steps, "101_em"), "101_em")
        self.assertIsNone(_resolve_step_key(steps, "em#102"))

    def test_per_system_run_dir_is_not_nested_again(self):
        self.assertEqual(
            system_dir_for("/batch/TV-FDME-27-No2", "TV-FDME-27-No2"),
            "/batch/TV-FDME-27-No2",
        )
        self.assertEqual(
            system_dir_for("/batch", "TV-FDME-27-No2"),
            "/batch/TV-FDME-27-No2",
        )
        self.assertEqual(
            registry_root_dir("/batch/TV-FDME-27-No2", "TV-FDME-27-No2"),
            "/batch",
        )


class InputHashCacheTests(unittest.TestCase):
    """输入哈希缓存：同一文件按 (路径, size, mtime) 只算一次。"""

    def setUp(self):
        self.ws = TempWorkspace()
        self.runner = Runner.__new__(Runner)
        self.runner._hash_cache = {}

    def tearDown(self):
        self.ws.cleanup()

    def test_same_file_hashed_once(self):
        path = self.ws.write("inputs/a.txt", "hello")
        calls = []
        real = runner_mod.sha256_file

        def counting(p):
            calls.append(p)
            return real(p)

        with patch.object(runner_mod, "sha256_file", counting):
            first = self.runner._hash_cached(path)
            second = self.runner._hash_cached(path)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)

    def test_changed_file_rehashed(self):
        path = self.ws.write("inputs/b.txt", "one")
        first = self.runner._hash_cached(path)
        time.sleep(0.01)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("two")
        os.utime(path, (time.time() + 1, time.time() + 1))
        second = self.runner._hash_cached(path)
        self.assertNotEqual(first, second)


class StepExtraArgsTests(unittest.TestCase):
    """步骤级 extra_args：透传步骤附加到 gmx 命令，其余步骤忽略。"""

    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def _ctx(self, step, params, cmd):
        from types import SimpleNamespace

        from mdkit.steps.base import StepContext

        return StepContext(
            system=SimpleNamespace(name="sysA", has_ligands=False),
            step=step,
            params=params,
            step_dir=self.ws.root,
            cwd=self.ws.root,
            registry=_FakeRegistry(),
            cmd=cmd,
            log=SimpleNamespace(info=lambda *a, **k: None),
            mdp_dir="",
        )

    def test_box_passthrough_extra_args(self):
        from mdkit.steps.box import BoxStep

        step = BoxStep()
        cmd = _FakeCmd()
        ctx = self._ctx(
            step,
            {"box_type": "cubic", "box_distance": 1.2, "center": True,
             "extra_args": "-noc"},
            cmd,
        )
        step.run(ctx)
        argv = cmd.calls[0]
        self.assertEqual(argv[0], "editconf")
        self.assertIn("-noc", argv)

    def test_solvate_passthrough_extra_args(self):
        from mdkit.steps.solvate import SolvateStep

        step = SolvateStep()
        cmd = _FakeCmd()
        ctx = self._ctx(
            step, {"solvent": "spc216.gro", "extra_args": "-maxwarn 1"}, cmd
        )
        step.exec_commands(ctx)
        argv = cmd.calls[0]
        self.assertEqual(argv[0], "solvate")
        self.assertEqual(argv[-2:], ["-maxwarn", "1"])

    def test_command_results_are_available_on_context(self):
        from mdkit.steps.box import BoxStep

        step = BoxStep()
        cmd = _FakeCmd()
        ctx = self._ctx(
            step,
            {
                "box_type": "cubic",
                "box_distance": 1.2,
                "center": True,
                "extra_args": "",
            },
            cmd,
        )
        step.exec_commands(ctx)
        self.assertEqual(len(ctx.command_results), 1)
        self.assertEqual(ctx.command_results[0]["kind"], "gmx")
        self.assertEqual(ctx.command_results[0]["argv"][0], "editconf")

    def test_ignore_step_accepts_extra_args(self):
        from mdkit.steps.env_check import EnvCheckStep

        validated = EnvCheckStep().validate_params(
            {"tools": [], "extra_args": "-ignored"}
        )
        self.assertNotIn("extra_args", validated)


if __name__ == "__main__":
    unittest.main()
