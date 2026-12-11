"""Concurrent run scheduler with resource slots.

A slot is an arbitrary set of extra mdrun arguments (e.g. GPU / pinoffset /
thread settings). mdkit never interprets these: it merges the user's
extra args and the slot args at the option level (deduplicated, last wins)
and injects the result into each system's md step before spawning
``mdkit run``.
"""

from __future__ import annotations

import copy
import logging
import os
import shlex
import subprocess
import sys
import time

import yaml

from mdkit.cliargs import merge_cli_options
from mdkit.config import SIM_STEPS, load_systems, load_workflow, load_yaml
from mdkit.exceptions import ConfigError
from mdkit.steps import load_steps
from mdkit.runner import effective_params


_log = logging.getLogger("mdkit")


MDKIT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mdkit")


def parse_slots(slot_args, resources_path=None):
    """Build slot list from --slot args and/or a resources yaml."""
    slots = []
    if resources_path:
        data = load_yaml(resources_path)
        raw_slots = data.get("slots", []) or []
        for s in raw_slots:
            slots.append({"name": s.get("name", "slot_%d" % len(slots)), "args": s.get("args", "")})
    for arg in slot_args or []:
        slots.append({"name": "slot_%d" % len(slots), "args": arg})
    if not slots:
        slots = [{"name": "slot_0", "args": ""}]
    return slots


def validate_slots(slots):
    """Fail fast on slot combinations GROMACS 2026 rejects (exit 1)."""
    from mdkit.cliargs import slot_missing_ntmpi

    for s in slots:
        problem = slot_missing_ntmpi(s.get("args", ""))
        if problem:
            raise ConfigError("槽位 %s: %s" % (s.get("name", "?"), problem))


def slot_gpu(slot) -> str:
    tokens = shlex.split(slot.get("args", ""))
    for i, tok in enumerate(tokens):
        if tok == "-gpu_id" and i + 1 < len(tokens):
            return tokens[i + 1]
    return None


def _strip_gpu_update(args: str) -> str:
    """Remove the -update option from an mdrun argument string.

    GPU update (-update gpu) is only supported for the md integrator,
    so EM (steep/cg) steps must not inherit it from the slot args.
    """
    from mdkit.cliargs import parse_options

    opts = [
        (name, value)
        for name, value in parse_options(shlex.split(args))
        if name != "-update"
    ]
    flat: list = []
    for name, value in opts:
        flat.append(name)
        if value is not None:
            flat.append(value)
    return shlex.join(flat)


def write_temp_systems(workflow, system, merged_extra, path: str,
                       extra_overrides: dict = None) -> None:
    """Write a one-system systems.yaml with slot args baked into overrides.

    ``merged_extra`` 可以是单个参数字符串（所有模拟步骤共用），也可以是
    ``{step_name: args}`` 映射（按步骤合并槽位参数与步骤 extra_args 的结果）；
    EM 步骤一律剥离 ``-update gpu``（该选项只支持 md 积分器）。

    ``extra_overrides`` is an optional ``{step_name: {param: value}}`` map
    merged on top of the system's own overrides (e.g. continue_cpt for
    checkpoint resume after a graceful interrupt).
    """
    if system.complex is not None:
        complex_ligands = []
        for lig in system.complex["ligands"]:
            entry = {"name": lig["name"], "charge": lig["charge"]}
            if lig.get("chain"):
                entry["chain"] = lig["chain"]
            complex_ligands.append(entry)
        body = {
            "complex": {
                "file": system.complex["file"],
                "ligands": complex_ligands,
            }
        }
    else:
        ligands = []
        for lig in system.ligands:
            entry = {
                "name": lig.name,
                "file": lig.file,
                "charge": lig.charge,
                "method": lig.method,
            }
            if lig.format != "auto":
                entry["format"] = lig.format
            if lig.names:
                entry["names"] = lig.names
            if lig.itp_file:
                entry["itp_file"] = lig.itp_file
            if lig.gro_file:
                entry["gro_file"] = lig.gro_file
            if not lig.split:
                entry["split"] = False
            if lig.source_mol_index is not None:
                entry["_source_mol_index"] = lig.source_mol_index
            ligands.append(entry)
        protein = (
            {"file": system.protein.chains[0]}
            if not system.protein.is_multimer
            else {"chains": system.protein.chains}
        )
        body = {"protein": protein, "ligands": ligands}
    merged_by_step = merged_extra if isinstance(merged_extra, dict) else None
    overrides = copy.deepcopy(system.overrides)
    for step_name in SIM_STEPS:
        if workflow.step_by_name(step_name):
            if merged_by_step is not None:
                step_extra = merged_by_step.get(step_name, "")
            else:
                step_extra = merged_extra
            if step_name == "em":
                step_extra = _strip_gpu_update(step_extra)
            overrides.setdefault(step_name, {})["extra_args"] = step_extra
    for step_name, extra in (extra_overrides or {}).items():
        overrides.setdefault(step_name, {}).update(extra)
    data = {
        "systems": [
            {
                "name": system.name,
                **body,
                "overrides": overrides,
            }
        ]
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)


def merged_extra_for_step(workflow, steps, system, step_name: str, slot_args: str) -> str:
    """Merge a slot template's args with the step's effective extra_args.

    步骤自身的 extra_args（workflow 步骤参数或体系 overrides）放在最后，
    冲突时优先于槽位参数。
    """
    spec = workflow.step_by_name(step_name)
    if spec is None:
        raise ConfigError("工作流缺少步骤: %s" % step_name)
    eff = effective_params(workflow, steps, system, spec)
    base = eff.get("extra_args") or ""
    merged = merge_cli_options(shlex.split(slot_args), shlex.split(base))
    return shlex.join(merged)


class SlotScheduler:
    """Runs a set of systems concurrently, one per free slot."""

    def __init__(
        self, workflow_path, systems_path, work_dir_base, log=None, safe=False
    ):
        self.workflow = load_workflow(workflow_path)
        self.systems_cfg = load_systems(systems_path)
        self.work_dir_base = os.path.abspath(work_dir_base)
        self.log = log
        self.safe = bool(safe)
        self.steps = load_steps(self.workflow.resolve_steps_dir())
        self.md_spec = self.workflow.step_by_name("md")
        if self.md_spec is None:
            raise ValueError("workflow 中缺少 md 步骤，无法并发运行")

    def _merged_by_step(self, system, base_slot) -> dict:
        """按步骤合并槽位参数与步骤自身 extra_args（步骤参数优先）。"""
        merged = {}
        for step_name in SIM_STEPS:
            if self.workflow.step_by_name(step_name):
                merged[step_name] = merged_extra_for_step(
                    self.workflow, self.steps, system, step_name, base_slot["args"]
                )
        return merged

    def _write_temp_systems(self, system, merged_extra, path) -> None:
        write_temp_systems(self.workflow, system, merged_extra, path)

    def _spawn(self, system_name, slot, test_dir):
        system = self.systems_cfg.system_by_name(system_name)
        if system is None:
            raise ValueError("体系不存在: %s" % system_name)
        batch_dir = os.path.join(test_dir, ".batch")
        tmp_systems = os.path.join(batch_dir, "%s.yaml" % system_name)
        merged = self._merged_by_step(system, slot)
        self._write_temp_systems(system, merged, tmp_systems)
        run_dir = os.path.join(test_dir, system_name)
        console = open(
            os.path.join(test_dir, "console_%s.log" % system_name), "w"
        )
        argv = [
            sys.executable,
            MDKIT_SCRIPT,
            "run",
            "-w",
            self.workflow.path,
            "-s",
            tmp_systems,
            "--system",
            system_name,
            "--work-dir",
            run_dir,
            "--json",
        ]
        if self.safe:
            argv.append("--safe")
        proc = subprocess.Popen(argv, stdout=console, stderr=subprocess.STDOUT)
        return proc, run_dir, console

    def run_test(
        self,
        test_name: str,
        systems_names,
        slots,
        tick=None,
    ):
        """Run systems concurrently on the given slots.

        ``tick(running)`` is called each poll cycle with
        ``{name: {"rundir": ..., "slot": index}}`` for live systems.
        Returns (results, wall_s).
        """
        test_dir = os.path.join(self.work_dir_base, test_name)
        os.makedirs(test_dir, exist_ok=True)
        queue = list(systems_names)
        slots = list(slots)
        running = {}
        slot_free = list(range(len(slots)))
        results = {}
        start = time.time()
        while queue or running:
            while queue and slot_free:
                name = queue.pop(0)
                si = slot_free.pop(0)
                proc, run_dir, console = self._spawn(name, slots[si], test_dir)
                running[name] = {
                    "proc": proc,
                    "slot": si,
                    "rundir": run_dir,
                    "console": console,
                    "start": time.time(),
                }
                if self.log:
                    self.log.info(
                        "[%s] 启动体系 %s（槽位 %d: %s）",
                        test_name,
                        name,
                        si,
                        slots[si]["args"] or "(无参数)",
                    )
            finished = []
            for name, info in running.items():
                rc = info["proc"].poll()
                if rc is not None:
                    finished.append(name)
                    results[name] = {
                        "exit": rc,
                        "slot": info["slot"],
                        "slot_args": slots[info["slot"]]["args"],
                        "wall_s": round(time.time() - info["start"], 1),
                    }
            for name in finished:
                slot_free.append(running[name]["slot"])
                try:
                    running[name]["console"].close()
                except Exception as exc:
                    _log.debug("关闭 console 日志失败（忽略）: %s", exc)
                del running[name]
            if tick:
                tick(running)
            if queue or running:
                time.sleep(5)
        wall = round(time.time() - start, 1)
        return results, wall, test_dir
