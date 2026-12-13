"""mdkit command-line interface."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile

from mdkit import __version__
from mdkit import doctor as doctor_mod
from mdkit.config import (
    ConfigError,
    load_systems,
    load_workflow,
    workflow_from_run_data,
)
from mdkit.exceptions import MdkitError
from mdkit.monitor import RunState
from mdkit.mdp import render_mdp, resolve_template
from mdkit.registry import FileRegistry, conventions_with_dirs
from mdkit.report import build_report, render_text
from mdkit.runner import (
    Runner,
    cmd_clean as runner_cmd_clean,
    cmd_retry as runner_cmd_retry,
    cmd_rollback as runner_cmd_rollback,
    cmd_skip as runner_cmd_skip,
    effective_params,
    registry_root_dir,
    step_dir_for,
)
from mdkit.steps import load_steps
from mdkit.versioning import today_version
from mdkit.gmx import CommandRunner
from mdkit.io import emit
from mdkit.progress import step_progress
from mdkit.planscript import render_system_script, write_plan_scripts
from mdkit.steps.base import StepContext, action_record as base_action_record


EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_RUN_FAILED = 2


def setup_logging(verbose: bool = False, log_path: str = "") -> logging.Logger:
    logger = logging.getLogger("mdkit")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        fmt = logging.Formatter(
            "[%(asctime)s] %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S"
        )
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(fmt)
        logger.addHandler(console)
    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            fh = logging.FileHandler(log_path, encoding="utf-8")
            fh.setFormatter(logging.Formatter(
                "[%(asctime)s] %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S"
            ))
            logger.addHandler(fh)
        except OSError as exc:
            logger.warning("无法创建日志文件 %s: %s", log_path, exc)
    return logger


def _load_pair(args):
    workflow = load_workflow(args.workflow)
    systems_cfg = load_systems(args.systems)
    work_dir = systems_cfg.resolve_work_dir(getattr(args, "work_dir", None))
    return workflow, systems_cfg, work_dir


def _selected(systems_cfg, names):
    if not names:
        return systems_cfg.systems
    result = []
    for name in names:
        system = systems_cfg.system_by_name(name)
        if system is None:
            raise ConfigError("体系不存在: %s" % name)
        result.append(system)
    return result


def cmd_doctor(args, log) -> int:
    report = doctor_mod.check_environment(
        tools=["obabel", "antechamber", "parmchk2", "acpype", "pymol"]
    )
    if args.json:
        emit(report, True)
        return report["exit_code"]
    for check in report["checks"]:
        mark = "OK  " if check["ok"] else ("ERR " if check["required"] else "WARN")
        print("[%s] %-20s %s" % (mark, check["name"], check["detail"]))
    return report["exit_code"]


def _plan_data(args, log) -> dict:
    """构造 plan 结构：每一步的目录、参数、输入、动作与输出。"""
    workflow, systems_cfg, work_dir = _load_pair(args)
    safe = bool(getattr(args, "safe", False))
    steps = load_steps(workflow.resolve_steps_dir())
    for spec in workflow.steps:
        if spec.name not in steps:
            raise ConfigError("工作流包含未知步骤: %s" % spec.name)
    produced = {}
    for spec in workflow.steps:
        for logical, _tpl, _opt in steps[spec.name].outputs:
            produced[logical] = spec.name
    result = {
        "workflow": workflow.name,
        "mdkit_version": __version__,
        "work_dir": work_dir,
        "layout": workflow.layout,
        "failure_policy": workflow.failure_policy,
        "safe": safe,
        "systems": [],
    }
    for system in _selected(systems_cfg, args.system):
        registry = FileRegistry(
            registry_root_dir(work_dir, system.name),
            system,
            conventions=conventions_with_dirs(workflow.dirs),
        )
        registry.preview_mode = True
        registry.register_system_sources(system)
        steps_out = []
        for spec in workflow.steps:
            step = steps[spec.name]
            params = effective_params(workflow, steps, system, spec)
            if spec.virtual:
                rec = {
                    "key": None,
                    "step": spec.name,
                    "gate": spec.gate_ref,
                    "dir": None,
                    "params": params,
                    "inputs": {},
                }
                steps_out.append(rec)
                continue
            step_dir = step_dir_for(workflow, work_dir, system.name, spec)
            stage_dir = (
                os.path.join(step_dir, workflow.stage_name) if safe else step_dir
            )
            chain_prev = workflow.chain_prev(spec)
            inputs = {}
            resolved = step.resolve_inputs_for(
                system,
                registry,
                step_spec=spec,
                workflow=workflow,
                chain_prev=chain_prev,
            )
            for logical in resolved:
                p = registry.get(logical)
                if p and os.path.isfile(p):
                    inputs[logical] = p
                elif logical in produced or registry.producer(logical):
                    inputs[logical] = "将由步骤 %s 生成" % (
                        produced.get(logical) or registry.producer(logical)
                    )
                else:
                    inputs[logical] = "未找到"
            rec = {
                "key": spec.key,
                "step": spec.name,
                "dir": step_dir,
                "params": params,
                "inputs": inputs,
                "description": step.description,
                "stage_name": workflow.stage_name,
                "safe": safe,
            }
            if "mdp" in params:
                rec["mdp"] = {
                    "spec": params["mdp"],
                    "overrides": params.get("mdp_overrides", {}),
                    "mdp_dir": workflow.resolve_mdp_dir(
                        _builtin_mdp_dir()
                    ),
                }
            rec["commands"] = []
            rec["actions"] = []
            rec["notes"] = []
            plan_ctx = None
            try:
                plan_ctx = StepContext(
                    system=system,
                    step=step,
                    spec=spec,
                    params=params,
                    step_dir=step_dir,
                    # 与 runner 一致：命令在临时工作区里执行，产物再搬回步骤目录
                    cwd=stage_dir,
                    registry=registry,
                    cmd=CommandRunner(log, dry_run=True),
                    log=log,
                    mdp_dir=workflow.resolve_mdp_dir(_builtin_mdp_dir()),
                    dry_run=True,
                    run_dir=work_dir,
                    workflow=workflow,
                    steps=steps,
                    chain_prev=chain_prev,
                )
                # 与 runner 共用 actions：命令含透传的 extra_args，
                # 纯 Python 处理按模块级函数记录。
                for action in step.actions(plan_ctx):
                    rec["actions"].append(
                        base_action_record(action, cwd=plan_ctx.cwd)
                    )
                    if action[0] == "py":
                        continue
                    _kind, argv, stdin = action[0], action[1], action[2]
                    prefix = "gmx " if action[0] == "gmx" else ""
                    line = prefix + CommandRunner.quote(argv)
                    if stdin:
                        line += "   <<< %r" % stdin.strip()
                    rec["commands"].append(line)
                if not rec["actions"]:
                    rec["notes"].append("该步骤没有需要执行的外部命令或文件处理")
            except Exception as exc:
                rec["commands_note"] = "（无法解析命令: %s）" % exc
            # Register this step's outputs so downstream steps can resolve.
            for logical, tpl, _opt in step.outputs:
                fname = tpl.format(system=system.name)
                registry.set(logical, os.path.join(step_dir, fname), producer=spec.name)
            if plan_ctx is not None:
                outputs, optional, in_place = plan_ctx.outputs_map()
                rec["outputs"] = {
                    logical: {
                        "rel": rel,
                        "optional": bool(optional.get(logical)),
                        "in_place": logical in in_place,
                    }
                    for logical, rel in outputs.items()
                }
                for logical, rel in outputs.items():
                    registry.set(
                        logical, os.path.join(step_dir, rel), producer=spec.name
                    )
            steps_out.append(rec)
        result["systems"].append({"name": system.name, "steps": steps_out})
        result["systems"][-1]["review_notes"] = getattr(
            system, "review_notes", []
        )
        slot = system.slot
        if slot is None and systems_cfg.slots:
            slot = systems_cfg.slots[0]["index"]
        result["systems"][-1]["system_slot"] = slot
        result["systems"][-1]["slot_args"] = (
            systems_cfg.template_args(slot) if slot is not None else ""
        )
    return result


def cmd_plan(args, log) -> int:
    result = _plan_data(args, log)
    script_dir = getattr(args, "script_dir", "")
    if script_dir:
        write_plan_scripts(result, script_dir, log)
        return EXIT_OK
    if getattr(args, "script", False):
        for sys_rec in result["systems"]:
            print(render_system_script(
                sys_rec,
                result["workflow"],
                result["work_dir"],
                safe=bool(result.get("safe", False)),
            ), end="")
        return EXIT_OK
    if args.json:
        emit(result, True)
    else:
        for sys_rec in result["systems"]:
            print("===== 体系: %s =====" % sys_rec["name"])
            for note in sys_rec.get("review_notes", []):
                print("  ⚠ %s" % note)
            for st in sys_rec["steps"]:
                if st.get("gate"):
                    print("  %-16s -> 暂停点 %s（无命令）" % (st["step"], st["gate"]))
                    continue
                print("  %-16s -> %s" % (st["step"], st["dir"]))
                if "mdp" in st:
                    print("       mdp: %s overrides=%s" % (st["mdp"]["spec"], st["mdp"]["overrides"]))
                for cmd in st.get("commands", []):
                    print("       $ %s" % cmd)
                if st.get("commands_note"):
                    print("       %s" % st["commands_note"])
    return EXIT_OK


def cmd_run(args, log) -> int:
    workflow, systems_cfg, work_dir = _load_pair(args)
    log_path = os.path.join(work_dir, "mdkit_run.log")
    setup_logging(verbose=args.verbose, log_path=log_path)
    runner = Runner(
        workflow,
        systems_cfg,
        work_dir,
        system_filter=args.system or None,
        from_step=args.from_step,
        force=args.force,
        safe=args.safe,
        timeout=args.timeout,
        log=log,
    )
    code = runner.run()
    if args.json:
        emit(build_report(RunState(work_dir).load()), True)
    return code


def cmd_resume(args, log) -> int:
    workflow, systems_cfg, work_dir = _load_pair(args)
    log_path = os.path.join(work_dir, "mdkit_resume.log")
    setup_logging(verbose=args.verbose, log_path=log_path)
    state = RunState(work_dir)
    if args.from_step and state.exists():
        for system in _selected(systems_cfg, args.system):
            try:
                cmd_retry(work_dir, system.name, args.from_step)
            except ConfigError as exc:
                raise ConfigError(
                    "体系 %s 无法从 %s 续跑: %s"
                    % (system.name, args.from_step, exc)
                )
    runner = Runner(
        workflow,
        systems_cfg,
        work_dir,
        system_filter=args.system or None,
        from_step=args.from_step,
        force=False,
        resume=True,
        safe=args.safe,
        timeout=args.timeout,
        log=log,
    )
    code = runner.run()
    if args.json:
        emit(build_report(RunState(work_dir).load()), True)
    return code


def cmd_batch(args, log) -> int:
    from mdkit.batch import SlotScheduler, parse_slots, validate_slots

    slots = parse_slots(args.slot, args.resources)
    validate_slots(slots)
    scheduler = SlotScheduler(
        args.workflow,
        args.systems,
        args.work_dir_base,
        log=log,
        safe=args.safe,
    )
    names = args.system or [s.name for s in scheduler.systems_cfg.systems]
    results, wall, _test_dir = scheduler.run_test("batch", names, slots)
    failed = any(r["exit"] != 0 for r in results.values())
    if args.json:
        emit(
            {
                "work_dir_base": args.work_dir_base,
                "wall_s": wall,
                "results": results,
                "exit": EXIT_RUN_FAILED if failed else EXIT_OK,
            },
            True,
        )
    else:
        log.info("batch 完成，墙钟 %.1fs", wall)
        for name, r in results.items():
            log.info("  %s: exit=%s slot=%s", name, r["exit"], r["slot"])
    return EXIT_RUN_FAILED if failed else EXIT_OK


def cmd_bench(args, log) -> int:
    from mdkit.bench import run_bench

    return run_bench(
        args.workflow,
        args.systems,
        args.work_dir_base,
        args.suite,
        log=log,
        system_filter=args.system,
        fresh=args.fresh,
    )


def cmd_watch(args, log) -> int:
    from mdkit.watch import run_watch

    return run_watch(
        queue_path=getattr(args, "queue", None),
        run_dir=args.run_dir,
        interval_min=args.interval,
        repair_timeout_min=args.repair_timeout,
        max_wait_min=args.max_wait,
        safe=getattr(args, "safe", False),
        log=log,
        json_events=args.json,
    )


def cmd_status(args, log) -> int:
    data, run_dir = _resolve_status(args.run_dir)
    if isinstance(data, list):
        # 给的是父目录：发现多个 run。
        base = os.path.abspath(args.run_dir)
        if args.json:
            emit(
                {
                    "run_dirs": {
                        os.path.relpath(d, base): _with_progress(RunState(d).load(), d)
                        for d in data
                    }
                },
                True,
            )
            return EXIT_OK
        if args.detail:
            for d in data:
                print("===== %s =====" % os.path.relpath(d, base))
                _print_single_run(RunState(d).load(), d, args.system, detail=True)
        else:
            _print_grouped_compact(base, data, args.system)
        return EXIT_OK
    if args.json:
        emit(_with_progress(data, run_dir), True)
        return EXIT_OK
    _print_single_run(data, run_dir, args.system, detail=args.detail)
    return EXIT_OK


_STATUS_ORDER = ("running", "done", "failed", "paused", "interrupted", "pending")


def _status_summary(statuses) -> str:
    counts = {}
    for status in statuses:
        counts[status] = counts.get(status, 0) + 1
    return "汇总: " + ", ".join(
        "%s %d" % (status, counts[status])
        for status in _STATUS_ORDER
        if counts.get(status)
    )


def _compact_line(name: str, status: str, sys_entry: dict, workflow, run_dir: str,
                  step_order: list) -> str:
    extra = _compact_detail(sys_entry, workflow, run_dir, name, step_order, status)
    return "[%s] %s%s" % (name, status, ("  " + extra) if extra else "")


def _print_grouped_compact(base: str, run_dirs: list, system_filter=None) -> None:
    """Compact parent-dir view: group runs by their parent directory."""
    groups = {}
    for d in run_dirs:
        parent = os.path.abspath(os.path.dirname(d))
        key = None if parent == os.path.abspath(base) else os.path.relpath(parent, base)
        groups.setdefault(key, []).append((d, RunState(d).load()))
    keys = ([None] if None in groups else []) + sorted(k for k in groups if k is not None)
    all_statuses = []
    for key in keys:
        for _d, data in groups[key]:
            for sys_entry in data.get("systems", {}).values():
                all_statuses.append(sys_entry.get("status", "pending"))
    if len(groups) > 1 and all_statuses:
        print(_status_summary(all_statuses))
    for key in keys:
        runs = groups[key]
        if key is not None:
            print("===== %s =====" % key)
        shown = []
        statuses = []
        for d, data in runs:
            workflow = workflow_from_run_data(data)
            step_order = workflow.step_keys() if workflow else []
            for name, sys_entry in data.get("systems", {}).items():
                if system_filter and name not in system_filter:
                    continue
                shown.append((name, sys_entry, d, workflow, step_order))
                statuses.append(sys_entry.get("status", "pending"))
        if shown:
            print(_status_summary(statuses))
            for name, sys_entry, d, workflow, step_order in shown:
                status = sys_entry.get("status", "pending")
                print(_compact_line(name, status, sys_entry, workflow, d, step_order))


def _resolve_status(run_dir):
    """Return (data, run_dir) for a single run, or (run_dirs_list, base)."""
    direct = os.path.join(run_dir, "run_status.json")
    if os.path.isfile(direct):
        data = RunState(run_dir).load()
        if not data:
            raise ConfigError("run 状态不存在: %s" % run_dir)
        return data, run_dir
    found = _discover_run_dirs(run_dir)
    if not found:
        raise ConfigError("run 状态不存在: %s" % run_dir)
    if len(found) == 1:
        data = RunState(found[0]).load()
        if not data:
            raise ConfigError("run 状态不存在: %s" % found[0])
        return data, found[0]
    return found, run_dir


def _discover_run_dirs(root: str, maxdepth: int = 4) -> list:
    """Find dirs containing run_status.json under root (depth-limited)."""
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return []
    root_depth = root.count(os.sep)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath.count(os.sep) - root_depth
        if depth > maxdepth:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d
            for d in dirnames
            if d not in (".stage", ".batch", ".git", "__pycache__", "inputs")
        ]
        if "run_status.json" in filenames:
            found.append(dirpath)
    return sorted(found)


def _print_single_run(data: dict, run_dir: str, system_filter=None, detail: bool = False) -> None:
    systems = data.get("systems", {})
    workflow = workflow_from_run_data(data)
    step_order = workflow.step_keys() if workflow else []
    shown = []
    for name, sys_entry in systems.items():
        if system_filter and name not in system_filter:
            continue
        shown.append((name, sys_entry))
    if not shown:
        print("（无体系状态）")
        return
    print(_status_summary(sys_entry.get("status", "pending") for _name, sys_entry in shown))
    for name, sys_entry in shown:
        status = sys_entry.get("status", "pending")
        if detail:
            print("[%s] %s" % (name, status))
            steps = sys_entry.get("steps", {})
            ordered = step_order + [k for k in steps if k not in step_order]
            for step_name in ordered:
                st = steps.get(step_name)
                if st is None:
                    continue
                dur = " %.1fs" % st["duration_s"] if st.get("duration_s") is not None else ""
                extra = ""
                if st.get("note"):
                    extra = "  (%s)" % st["note"]
                elif st.get("error"):
                    extra = "  (%s)" % st["error"]
                prog = ""
                if st.get("status") == "running" and workflow:
                    p = _step_progress(workflow, run_dir, name, step_name)
                    if p:
                        parts = []
                        if p.get("step") is not None:
                            parts.append(
                                "step %s/%s (%.1f%%), t=%.1f ps"
                                % (
                                    p["step"],
                                    p["nsteps"] or "?",
                                    p["percent"] or 0.0,
                                    p["time_ps"] or 0.0,
                                )
                            )
                        if p.get("remaining"):
                            parts.append(p["remaining"])
                        if parts:
                            prog = "   " + " | ".join(parts)
                print("  %-16s %-14s%s%s%s" % (step_name, st.get("status"), dur, extra, prog))
            if workflow and status == "paused":
                gates = sys_entry.get("gates") or {}
                for g in workflow.virtual_gates():
                    if gates.get(g.gate_ref, "pending") != "released":
                        print("  %-16s %-14s  （暂停点 %s，等待放行）" % (
                            g.gate_ref, "awaiting_input", g.gate_ref
                        ))
            continue
        extra = _compact_detail(
            sys_entry, workflow, run_dir, name, step_order, status
        )
        print("[%s] %s%s" % (name, status, ("  " + extra) if extra else ""))


def _compact_detail(sys_entry: dict, workflow, run_dir: str, name: str,
                    step_order: list, status: str) -> str:
    """One-line key detail for a system in compact status view."""
    steps = sys_entry.get("steps", {})
    ordered = step_order + [k for k in steps if k not in step_order]
    if status == "running":
        for step_name in ordered:
            st = steps.get(step_name)
            if st and st.get("status") == "running":
                parts = [step_name]
                if workflow:
                    p = _step_progress(workflow, run_dir, name, step_name)
                    if p:
                        if p.get("step") is not None:
                            parts.append(
                                "step %s/%s (%.1f%%), t=%.1f ps"
                                % (
                                    p["step"],
                                    p["nsteps"] or "?",
                                    p["percent"] or 0.0,
                                    p["time_ps"] or 0.0,
                                )
                            )
                        if p.get("remaining"):
                            parts.append(p["remaining"])
                return "  ".join(parts)
    elif status == "failed":
        for step_name in ordered:
            st = steps.get(step_name)
            if st and st.get("status") == "failed":
                err = st.get("error") or st.get("note") or ""
                if len(err) > 100:
                    err = err[:97] + "..."
                return "%s  (%s)" % (step_name, err)
    elif status == "paused":
        for step_name in ordered:
            st = steps.get(step_name)
            if st and st.get("status") == "awaiting_input":
                note = st.get("note") or ""
                if len(note) > 80:
                    note = note[:77] + "..."
                return "%s  (%s)" % (step_name, note)
        if workflow:
            gates = sys_entry.get("gates") or {}
            unreleased = [
                g.gate_ref
                for g in workflow.virtual_gates()
                if gates.get(g.gate_ref, "pending") != "released"
            ]
            if unreleased:
                return "暂停点 %s（等待放行）" % ", ".join(unreleased)
    elif status == "interrupted":
        return sys_entry.get("note") or ""
    return ""


def _workflow_step_order(data: dict):
    """Return workflow step names in execution order (empty if unknown)."""
    wf = workflow_from_run_data(data)
    return wf.step_keys() if wf else []


def _step_progress(workflow, run_dir: str, system_name: str, step_name: str):
    return step_progress(workflow, run_dir, system_name, step_name)


def _with_progress(data: dict, run_dir: str) -> dict:
    """Return a copy of the status with live progress injected (not persisted)."""
    import copy

    out = copy.deepcopy(data)
    workflow = workflow_from_run_data(data)
    if not workflow:
        return out
    for name, sys_entry in out.get("systems", {}).items():
        gates = sys_entry.get("gates") or {}
        sys_entry["gates"] = {
            g.gate_ref: gates.get(g.gate_ref, "pending")
            for g in workflow.virtual_gates()
        }
        for step_name, st in sys_entry.get("steps", {}).items():
            if st.get("status") == "running":
                p = _step_progress(workflow, run_dir, name, step_name)
                if p:
                    st["progress"] = p
    return out


def cmd_report(args, log) -> int:
    data = RunState(args.run_dir).load()
    if not data:
        raise ConfigError("run 状态不存在: %s" % args.run_dir)
    report = build_report(data)
    if args.json:
        emit(report, True)
    else:
        print(render_text(report))
    return EXIT_RUN_FAILED if report["failures"] else EXIT_OK


def cmd_mdp_show(args, log) -> int:
    workflow, systems_cfg, work_dir = _load_pair(args)
    steps = load_steps(workflow.resolve_steps_dir())
    try:
        spec = workflow.resolve_spec(args.step)
    except ConfigError:
        raise ConfigError(
            "工作流中不存在步骤: %s（可用: %s）"
            % (args.step, ", ".join(workflow.step_keys()))
        )
    step_cls = steps.get(spec.name)
    if step_cls is None:
        raise ConfigError("未知步骤类型: %s" % spec.name)
    system = systems_cfg.system_by_name(args.system)
    if system is None:
        raise ConfigError("体系不存在: %s" % args.system)
    params = effective_params(workflow, steps, system, spec)
    mdp_spec = params.get("mdp")
    if not mdp_spec:
        raise ConfigError("步骤 %s 没有 mdp 参数" % spec.name)
    mdp_dir = workflow.resolve_mdp_dir(_builtin_mdp_dir())
    template = resolve_template(mdp_spec, mdp_dir)
    fd, tmp = tempfile.mkstemp(suffix=".mdp", prefix="mdkit_mdp_")
    try:
        os.close(fd)
        info = render_mdp(template, params.get("mdp_overrides", {}), tmp)
        with open(tmp, "r", encoding="utf-8") as fh:
            content = fh.read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if args.json:
        emit({"system": system.name, "step": spec.name, "mdp": info, "content": content}, True)
    else:
        print("# 有效 mdp（模板: %s）" % template)
        print(content)
    return EXIT_OK


def cmd_skip(args, log) -> int:
    result = runner_cmd_skip(
        args.run_dir, args.system, args.step, args.reason, args.output
    )
    emit(result, args.json)
    return EXIT_OK


def cmd_retry(args, log) -> int:
    result = runner_cmd_retry(
        args.run_dir, args.system, args.step, getattr(args, "select", None)
    )
    emit(result, args.json)
    return EXIT_OK


def cmd_rollback(args, log) -> int:
    result = runner_cmd_rollback(args.run_dir, args.system, args.step)
    emit(result, args.json)
    return EXIT_OK


def cmd_clean(args, log) -> int:
    result = runner_cmd_clean(args.run_dir, args.system, args.from_step, args.yes)
    if args.json:
        emit(result, True)
    else:
        print("清理结果（confirmed=%s）:" % result["confirmed"])
        for f in result["files"]:
            print("  - %s" % f)
    return EXIT_OK


def cmd_new_step(args, log) -> int:
    name = args.name
    if not name or not name.replace("_", "").isalnum():
        raise ConfigError("步骤名只能包含字母、数字和下划线: %s" % name)
    if args.dir:
        target_dir = os.path.abspath(args.dir)
    else:
        target_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "steps"
        )
    os.makedirs(target_dir, exist_ok=True)
    path = os.path.join(target_dir, name + ".py")
    if os.path.exists(path):
        raise ConfigError("步骤文件已存在: %s" % path)
    class_name = "".join(part.capitalize() for part in name.split("_")) + "Step"
    template = (
        _STEP_TEMPLATE.replace("__NAME__", name)
        .replace("__CLASS__", class_name)
        .replace("__VERSION__", today_version(1))
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(template)
    result = {"created": path, "registered": "自动注册（steps/__init__.py 扫描）"}
    if args.json:
        emit(result, True)
    else:
        print("已生成步骤模板: %s" % path)
        print("实现 run(ctx) 后即可在 workflow.yaml 中使用步骤 %s" % name)
    return EXIT_OK


_STEP_TEMPLATE = '''"""__NAME__ step (scaffolded by mdkit new-step)."""

from __future__ import annotations

from mdkit.steps.base import Step


class __CLASS__(Step):
    name = "__NAME__"
    version = "__VERSION__"
    description = "TODO: 描述此步骤"
    # 如该步骤可安全从检查点继续，声明 True 并实现
    # find_resume_checkpoint(ctx)；否则 resume 会从头重跑。
    supports_resume = False
    inputs = []            # 逻辑输入名，例如 ["processed_gro"]
    outputs = []           # 例如 [("my_out", "{system}_my_out.dat", False)]
    param_schema = {
        # "my_param": {"type": str, "default": "value"},
    }
    env_requirements = []

    def run(self, ctx) -> None:
        # 只在本步骤目录（ctx.cwd）内写文件；gmx 必须走 ctx.run_gmx()。
        # 示例：
        # out = ctx.register_output("my_out", "{system}_my_out.dat".format(system=ctx.system.name))
        # with open(out, "w") as fh:
        #     fh.write("hello\\n")
        #
        # 纯 Python 处理请写成模块级函数，并在 actions() 里声明后由这里
        # 调用 self.execute(ctx)：
        #     def actions(self, ctx):
        #         return [("py", my_helper, (out,), {})] + super().actions(ctx)
        # 这样 mdkit plan --script 生成的脚本才能复现同一步骤。
        raise NotImplementedError("请实现 %s.run()" % self.name)
'''


def _builtin_mdp_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "configs", "mdp")


def _add_queue_arg(pp):
    pp.add_argument("-q", "--queue", required=True, help="queue.json 路径")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mdkit",
        description="mdkit - 模块化 GROMACS MD 工作流工具（v%s）" % __version__,
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="环境检查")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("plan", help="dry-run 预览")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--system", action="append")
    p.add_argument("--work-dir")
    p.add_argument("--safe", action="store_true", help="启用 .stage 事务暂存")
    p.add_argument(
        "--script",
        action="store_true",
        help="输出可直接执行的 bash 脚本（按步骤分段，含目录准备与提交）",
    )
    p.add_argument(
        "--script-dir",
        help="把每个体系的脚本写入该目录（<体系>.sh）",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("run", help="执行工作流")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--system", action="append")
    p.add_argument("--from", dest="from_step", help="从指定步骤开始")
    p.add_argument("--force", action="store_true", help="强制重跑已完成的步骤")
    p.add_argument("--work-dir")
    p.add_argument("--safe", action="store_true", help="启用 .stage 事务暂存")
    p.add_argument("--timeout", type=float, default=None, help="单条命令超时秒数")
    p.add_argument("--json", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("resume", help="从上次未完成步骤继续执行")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--system", action="append")
    p.add_argument("--from", dest="from_step", help="从指定步骤开始")
    p.add_argument("--work-dir")
    p.add_argument("--safe", action="store_true", help="启用 .stage 事务暂存")
    p.add_argument("--timeout", type=float, default=None, help="单条命令超时秒数")
    p.add_argument("--json", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("status", help="查询运行状态")
    p.add_argument("run_dir")
    p.add_argument("--system", action="append")
    p.add_argument("--detail", action="store_true", help="展开每个体系的完整步骤列表")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("batch", help="按资源槽位并发运行多个体系")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--work-dir", dest="work_dir_base", required=True)
    p.add_argument("--slot", action="append", default=[], help="槽位额外参数串（可重复）")
    p.add_argument("--resources", help="槽位资源 YAML")
    p.add_argument("--system", action="append")
    p.add_argument("--safe", action="store_true", help="子 run 启用 .stage 事务暂存")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("bench", help="基准测试套件（串行测试 + GPU/CPU 采样）")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--work-dir", dest="work_dir_base", required=True)
    p.add_argument("--suite", required=True, help="bench.yaml 套件文件")
    p.add_argument("--system", action="append")
    p.add_argument(
        "--fresh",
        action="store_true",
        help="删除存在历史运行的测试目录后重建（基准要求全新 10ns）",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_bench)

    # ---- unified control entry: mdkit ctl ---------------------------
    from mdkit.ctl import (
        ctl_clean,
        ctl_exec,
        ctl_force,
        ctl_init,
        ctl_queue,
        ctl_retry,
        ctl_resume,
        ctl_rollback,
        ctl_skip,
        ctl_status,
    )

    p = sub.add_parser("ctl", help="统一控制入口（状态/队列/执行/干预）")
    ctl_sub = p.add_subparsers(dest="ctl_action", required=True)

    pp = ctl_sub.add_parser("status", help="队列状态")
    _add_queue_arg(pp)
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_status)

    pp = ctl_sub.add_parser("init", help="创建队列")
    pp.add_argument("-w", "--workflow", required=True)
    pp.add_argument("-s", "--systems", required=True)
    pp.add_argument("--work-dir", dest="work_dir_base", required=True)
    pp.add_argument("--concurrency", type=int, default=None)
    pp.add_argument("--slot", action="append", default=[], help="追加 mdrun 参数串（数字自动续编）")
    pp.add_argument("--system", action="append")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_init)

    pp = ctl_sub.add_parser("queue", help="队列控制")
    qsub = pp.add_subparsers(dest="queue_action", required=True)
    for qa in ("add", "remove", "hold", "release"):
        qp = qsub.add_parser(qa)
        _add_queue_arg(qp)
        qp.add_argument("--system", action="append", required=True)
        qp.add_argument("--json", action="store_true")
        qp.set_defaults(func=ctl_queue)
    qp = qsub.add_parser("list")
    _add_queue_arg(qp)
    qp.add_argument("--json", action="store_true")
    qp.set_defaults(func=ctl_queue)
    qp = qsub.add_parser("sync")
    _add_queue_arg(qp)
    qp.add_argument("--json", action="store_true")
    qp.set_defaults(func=ctl_queue)

    pp = ctl_sub.add_parser("exec", help="执行控制")
    esub = pp.add_subparsers(dest="exec_action", required=True)
    ep = esub.add_parser("start", help="启动 watch")
    _add_queue_arg(ep)
    ep.add_argument("--interval", type=float, default=3.0, help="轮询间隔（分钟，默认 3）")
    ep.add_argument("--repair-timeout", type=float, default=30.0, help="修复等待（分钟，默认 30，0=不限时）")
    ep.add_argument("--max-wait", type=float, default=None, help="最大运行时长（分钟）")
    ep.add_argument("--safe", action="store_true", help="子 run 启用 .stage 事务暂存")
    ep.add_argument("--json", action="store_true")
    ep.set_defaults(func=ctl_exec)
    ep = esub.add_parser("stop")
    _add_queue_arg(ep)
    ep.add_argument(
        "--force",
        action="store_true",
        help="直接 SIGKILL 终止 mdrun（不保存 checkpoint）；默认第二次 stop 是注入 SIGINT 优雅中断",
    )
    ep.add_argument("--json", action="store_true")
    ep.set_defaults(func=ctl_exec)
    ep = esub.add_parser("status")
    _add_queue_arg(ep)
    ep.add_argument("--json", action="store_true")
    ep.set_defaults(func=ctl_exec)

    pp = ctl_sub.add_parser("retry", help="重置体系步骤为待执行")
    _add_queue_arg(pp)
    pp.add_argument("system")
    pp.add_argument("step", nargs="?", default=None)
    pp.add_argument("--force", action="store_true", help="中断当前 step 后从头重跑（不续跑）")
    pp.add_argument("--select", default=None, help="同名歧义时选择候选 key（如 2）")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_retry)

    pp = ctl_sub.add_parser("resume", help="从上次未完成步骤继续执行")
    _add_queue_arg(pp)
    pp.add_argument("--system", action="append")
    pp.add_argument("--from", dest="from_step")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_resume)

    pp = ctl_sub.add_parser("force", help="等同 retry --force：中断当前 step 后从头重跑")
    _add_queue_arg(pp)
    pp.add_argument("system")
    pp.add_argument("step", nargs="?", default=None)
    pp.add_argument("--select", default=None, help="同名歧义时选择候选 key（如 2）")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_force)

    pp = ctl_sub.add_parser("skip", help="放行步骤（manual_check/修复确认）")
    _add_queue_arg(pp)
    pp.add_argument("system")
    pp.add_argument("step")
    pp.add_argument("--reason", default="")
    pp.add_argument("--output", action="append", default=[], help="logical=path")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_skip)

    pp = ctl_sub.add_parser("rollback", help="回退步骤并失效下游")
    _add_queue_arg(pp)
    pp.add_argument("system")
    pp.add_argument("step", nargs="?", default=None)
    pp.add_argument("--force", action="store_true")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_rollback)

    pp = ctl_sub.add_parser("clean", help="删除失效输出（需 --yes）")
    _add_queue_arg(pp)
    pp.add_argument("system")
    pp.add_argument("--from", dest="from_step")
    pp.add_argument("--yes", action="store_true")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=ctl_clean)

    # ---- long-running executor --------------------------------------
    p = sub.add_parser("watch", help="常驻执行器（消费队列或监督单 run）")
    p.add_argument("--queue", help="queue.json 路径")
    p.add_argument("run_dir", nargs="?", help="单 run 目录（与 --queue 二选一）")
    p.add_argument("--interval", type=float, default=3.0, help="轮询间隔（分钟，默认 3）")
    p.add_argument("--repair-timeout", type=float, default=30.0, help="修复等待（分钟，默认 30，0=不限时）")
    p.add_argument("--max-wait", type=float, default=None, help="最大运行时长（分钟，到期未完成退出 2）")
    p.add_argument("--safe", action="store_true", help="子 run 启用 .stage 事务暂存")
    p.add_argument("--json", action="store_true", help="输出 JSON 事件行")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("report", help="汇总报告与错误清单")
    p.add_argument("run_dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("mdp-show", help="查看渲染后的有效 mdp")
    p.add_argument("-w", "--workflow", required=True)
    p.add_argument("-s", "--systems", required=True)
    p.add_argument("--system", required=True)
    p.add_argument("step")
    p.add_argument("--work-dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_mdp_show)

    p = sub.add_parser("skip", help="人工/Codex 放行步骤")
    p.add_argument("run_dir")
    p.add_argument("system")
    p.add_argument("step")
    p.add_argument("--reason", default="")
    p.add_argument("--output", action="append", default=[], help="logical=path")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_skip)

    p = sub.add_parser("retry", help="重置步骤为待执行")
    p.add_argument("run_dir")
    p.add_argument("system")
    p.add_argument("step", nargs="?", default=None)
    p.add_argument("--select", default=None, help="同名歧义时选择候选 key（如 2）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_retry)

    p = sub.add_parser("rollback", help="回退步骤并失效下游（不删除文件）")
    p.add_argument("run_dir")
    p.add_argument("system")
    p.add_argument("step", nargs="?", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("clean", help="删除失效输出（需确认）")
    p.add_argument("run_dir")
    p.add_argument("system")
    p.add_argument("--from", dest="from_step")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("new-step", help="生成步骤模块脚手架")
    p.add_argument("name")
    p.add_argument("--dir", help="外部步骤目录（默认内置 steps/）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_new_step)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    log = setup_logging(verbose=getattr(args, "verbose", False))
    try:
        return int(args.func(args, log) or EXIT_OK)
    except ConfigError as exc:
        log.error("配置错误: %s", exc)
        return EXIT_CONFIG
    except MdkitError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        log.warning("用户中断")
        return 130
