"""Run orchestration: state machine, signatures, intervention, rollback."""

from __future__ import annotations

import json
import os
import logging
import shutil
import signal
import time
from typing import Dict, List, Optional

from mdkit.config import workflow_from_run_data
from mdkit.exceptions import (
    ChoiceError,
    ConfigError,
    InputError,
    MdkitError,
)
from mdkit.gmx import CommandRunner
from mdkit.monitor import RunLock, RunState, load_or_init_status, new_step_state
from mdkit.registry import FileRegistry, conventions_with_dirs
from mdkit.signature import output_record, sha256_file, step_signature
from mdkit.io import atomic_write_json
from mdkit.steps import load_steps
from mdkit.steps.base import StepContext
from mdkit.transaction import Transaction


class Runner:
    def __init__(
        self,
        workflow,
        systems_cfg,
        work_dir: str,
        system_filter: Optional[List[str]] = None,
        from_step: Optional[str] = None,
        force: bool = False,
        resume: bool = False,
        safe: bool = False,
        timeout: Optional[float] = None,
        log=None,
    ):
        self.workflow = workflow
        self.systems_cfg = systems_cfg
        self.work_dir = os.path.abspath(work_dir)
        self.system_filter = system_filter
        self.from_step = from_step
        self.force = force
        self.resume = resume
        self.safe = safe
        self.timeout = timeout
        self.log = log if log is not None else logging.getLogger("mdkit")
        self.steps = load_steps(workflow.resolve_steps_dir())
        self._validate_workflow_steps()
        self.cmd = CommandRunner(log, dry_run=False, timeout=timeout)
        self._interrupted = False
        self._failed_any = False
        self._stop_all = False
        self._hash_cache: Dict[tuple, str] = {}
        self.state = None

    # ------------------------------------------------------------------
    def _validate_workflow_steps(self) -> None:
        for spec in self.workflow.steps:
            if spec.name not in self.steps:
                raise ConfigError(
                    "工作流包含未知步骤: %s（可用: %s）"
                    % (spec.name, ", ".join(sorted(self.steps)))
                )
        if self.from_step:
            # 支持 步骤键(08_em) / 名称(em) / 名称#N(em#2)
            self.workflow.resolve_spec(self.from_step)
        for system in self.systems_cfg.systems:
            for key in system.overrides:
                if self.workflow.step_by_name(key) is None:
                    # systems.yaml 是共享数据：不属于当前工作流的 overrides 忽略。
                    if self.log:
                        self.log.warning(
                            "体系 %s 的 overrides 包含当前工作流不存在的步骤 %s，已忽略",
                            system.name,
                            key,
                        )

    def _step_dir(self, system_name: str, spec) -> str:
        return step_dir_for(self.workflow, self.work_dir, system_name, spec)

    def _effective_params(self, system, spec) -> dict:
        return effective_params(self.workflow, self.steps, system, spec)

    def _make_ctx(
        self,
        system,
        spec,
        step,
        params,
        step_dir,
        cwd,
        registry,
        mdp_dir,
        choice_answer=None,
        chain_prev: bool = False,
    ):
        return StepContext(
            system=system,
            step=step,
            spec=spec,
            params=params,
            step_dir=step_dir,
            cwd=cwd,
            registry=registry,
            cmd=self.cmd,
            log=self.log,
            mdp_dir=mdp_dir,
            dry_run=False,
            force=self.force,
            run_dir=self.work_dir,
            workflow=self.workflow,
            steps=self.steps,
            choice_answer=choice_answer,
            chain_prev=chain_prev,
        )

    def _chain_prev(self, spec) -> bool:
        """同名步骤多次出现时，后续出现接续上一次输出。"""
        return self.workflow.chain_prev(spec)

    def _resume_start_index(self, sys_entry) -> int:
        gates = sys_entry.get("gates") or {}
        for index, spec in enumerate(self.workflow.steps):
            if spec.virtual:
                if gates.get(spec.gate_ref, "pending") != "released":
                    return index
                continue
            st = _step_state(sys_entry, spec)
            if st.get("status") == "done":
                continue
            if st.get("status") == "skipped" and st.get("released"):
                continue
            return index
        return len(self.workflow.steps)

    def _prepare_resume_checkpoint(self, step, ctx, signature, st) -> str:
        source = step.find_resume_checkpoint(ctx)
        if not source or not os.path.isfile(source):
            return ""
        source = os.path.abspath(source)
        resume_dir = os.path.join(ctx.step_dir, ".resume")
        os.makedirs(resume_dir, exist_ok=True)
        stable = os.path.join(resume_dir, os.path.basename(source))
        meta_path = stable + ".json"
        stage_dir = os.path.abspath(ctx.cwd)
        if source == stable:
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                meta = {}
            if meta.get("signature") != signature:
                self.log.warning(
                    "忽略不兼容 checkpoint（步骤签名已变化）: %s", source
                )
                return ""
            return stable
        if source.startswith(stage_dir + os.sep):
            running_signature = st.get("running_signature")
            if running_signature and running_signature != signature:
                self.log.warning(
                    "忽略不兼容 checkpoint（运行签名与当前签名不同）: %s",
                    source,
                )
                return ""
            shutil.copy2(source, stable)
            atomic_write_json(
                meta_path,
                {
                    "signature": signature,
                    "workflow_fingerprint": self.workflow.fingerprint,
                    "source": source,
                    "sha256": sha256_file(stable),
                },
                prefix=".resume_meta_",
            )
            return stable
        return ""

    def _registry(self, system, data) -> FileRegistry:
        registry = FileRegistry(
            registry_root_dir(self.work_dir, system.name),
            system,
            conventions=conventions_with_dirs(self.workflow.dirs),
        )
        registry.register_system_sources(system)
        sys_entry = data["systems"].get(system.name, {})
        for spec in self.workflow.steps:
            st = _step_state(sys_entry, spec)
            for logical, rec in (st.get("outputs") or {}).items():
                if os.path.exists(rec.get("path", "")):
                    registry.set(logical, rec["path"], producer=spec.name)
        return registry

    def _register_recorded_outputs(self, registry, sys_entry, spec) -> None:
        """把某步骤已记录、且仍存在于磁盘的产物回填进 registry。

        registry 必须只反映“工作流上已经走过的步骤”。``_registry`` 会把
        全部步骤的产物预注册一遍（同名逻辑名后者覆盖前者），若走到的步骤
        不回填，链式输入（如 ``em_gro``）就会解析到最后一个同名步骤
        （``13_em``）而不是真正的上一个（``10_em``），输入哈希随之变化、
        下游被误判为需要重算。
        """
        st = _step_state(sys_entry, spec)
        for logical, rec in (st.get("outputs") or {}).items():
            if os.path.exists(rec.get("path", "")):
                registry.set(logical, rec["path"], producer=spec.name)

    def _hash_cached(self, path: str) -> str:
        """``sha256_file``，按 (路径, 大小, mtime_ns) 在实例内缓存。

        同一步骤的输入会被哈希两遍（_mark_stale 判失效、_run_system 建
        签名），2 GB 轨迹按实测 814 MB/s 要多花约 2.5 秒，翻倍更甚。
        """
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
        digest = self._hash_cache.get(key)
        if digest is None:
            digest = sha256_file(path)
            self._hash_cache[key] = digest
        return digest

    def _check_inputs(self, step, system, registry,
                      chain_prev: bool = False, spec=None) -> Dict[str, str]:
        """Resolve declared inputs; raise InputError listing missing files.

        Returns logical name -> sha256 for every input that exists. Optional
        inputs that are absent are skipped silently, required ones collected
        into the error. Also used by ``_mark_stale`` for signature
        comparison, where a missing input simply means "recompute".
        """
        missing = []
        hashes = {}
        optional = set(step.optional_inputs)
        seen = set()
        inputs = step.resolve_inputs_for(
            system,
            registry,
            step_spec=spec,
            workflow=self.workflow,
            chain_prev=chain_prev,
        )
        for logical in inputs:
            if logical in seen:
                continue
            seen.add(logical)
            path = registry.get(logical)
            if path is None or not os.path.isfile(path):
                if logical in optional:
                    continue
                missing.append(logical)
                continue
            hashes[logical] = self._hash_cached(path)
        if missing:
            raise InputError(
                "步骤 %s 缺少输入: %s" % (step.name, ", ".join(missing)),
                details={"missing": missing},
            )
        return hashes

    # ------------------------------------------------------------------
    def run(self) -> int:
        self._install_signal_handlers()
        os.makedirs(self.work_dir, exist_ok=True)
        lock = RunLock(self.work_dir)
        lock.acquire(timeout=0.0)
        state = RunState(self.work_dir)
        self.state = state
        step_ids = self.workflow.step_ids()
        try:
            data = load_or_init_status(
                self.work_dir,
                self.workflow.name,
                self.workflow.path,
                self.systems_cfg.path,
                self.systems_cfg.systems,
                step_ids,
                self.workflow.fingerprint,
            )
            self._mark_stale(data)
            selected = self._selected_systems()
            for system in selected:
                if self._interrupted:
                    break
                self._run_system(data, system)
                if self._stop_all:
                    break
            self.state.save(data)
            self._print_summary(data)
        finally:
            lock.release()
        if self._failed_any:
            return 2
        return 0

    def _install_signal_handlers(self) -> None:
        def handler(signum, frame):
            self._interrupted = True
            self.cmd.interrupt()

        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    def _selected_systems(self) -> list:
        systems = self.systems_cfg.systems
        if not self.system_filter:
            return systems
        result = []
        for name in self.system_filter:
            system = self.systems_cfg.system_by_name(name)
            if system is None:
                raise ConfigError("--system 指定的体系不存在: %s" % name)
            result.append(system)
        return result

    def _mark_stale(self, data) -> None:
        for system in self.systems_cfg.systems:
            sys_entry = data["systems"].get(system.name)
            if not sys_entry:
                continue
            registry = self._registry(system, data)
            stale_until = None
            for spec in self.workflow.steps:
                if spec.virtual:
                    continue
                st = _step_state(sys_entry, spec)
                if stale_until is not None and st.get("status") == "done":
                    st["status"] = "stale"
                    st["note"] = "上游输入或参数已变化，需要重算"
                    continue
                if st.get("status") != "done":
                    # 已放行的步骤不会重跑，其产物要参与下游校验；其余非
                    # done 步骤（失败/待执行）都会重跑，产物由重跑结果决定。
                    if st.get("status") == "skipped" and st.get("released"):
                        self._register_recorded_outputs(registry, sys_entry, spec)
                    continue
                try:
                    step = self.steps[spec.name]
                    params = self._effective_params(system, spec)
                    hashes = self._check_inputs(
                        step, system, registry, spec=spec,
                        chain_prev=self._chain_prev(spec),
                    )
                    mdp_info = step.mdp_signature(
                        params,
                        self.workflow.resolve_mdp_dir(self._builtin_mdp_dir()),
                    )
                    current = step_signature(
                        step.name,
                        step.version,
                        params,
                        hashes,
                        mdp_info=mdp_info,
                    )
                except InputError:
                    # 输入缺失/不可读：算不出当前签名，直接判为需要重算。
                    current = None
                except Exception as exc:
                    self.log.debug(
                        "[%s] 计算 %s 的签名失败（视为已失效）: %s",
                        system.name, spec.key, exc,
                    )
                    current = None
                if current != st.get("signature"):
                    st["status"] = "stale"
                    st["note"] = "参数或输入已变化，需要重算"
                    stale_until = spec.index
                    continue
                # 走到哪一步就把哪一步的产物回填进 registry（与 _run_system
                # 的跳过路径一致），下游校验才与真实运行的解析结果相同。
                self._register_recorded_outputs(registry, sys_entry, spec)

    # ------------------------------------------------------------------
    def _run_system(self, data, system) -> None:
        sys_entry = data["systems"][system.name]
        sys_entry["status"] = "running"
        self.log.info("===== 处理体系: %s =====", system.name)
        for note in getattr(system, "review_notes", []):
            self.log.warning("[%s] ⚠ %s", system.name, note)
        registry = self._registry(system, data)
        start_index = 0
        if self.from_step:
            start_index = self.workflow.resolve_spec(self.from_step).index
        elif self.resume:
            start_index = self._resume_start_index(sys_entry)
        # registry 只应反映“已经走过的步骤”：--from 时先把起点之前的步骤
        # 按出现顺序回填，否则链式输入会落到预注册里最后一个同名步骤上。
        for spec in self.workflow.steps[:start_index]:
            if not spec.virtual:
                self._register_recorded_outputs(registry, sys_entry, spec)
        for spec in self.workflow.steps[start_index:]:
            if self._interrupted:
                self.log.warning("检测到中断，停止体系 %s", system.name)
                sys_entry["status"] = "interrupted"
                return
            if spec.virtual:
                gates = sys_entry.setdefault("gates", {})
                if gates.get(spec.gate_ref, "pending") == "released":
                    self.log.info(
                        "[%s] 跳过暂停点 %s（已放行）", system.name, spec.gate_ref
                    )
                    continue
                gates.setdefault(spec.gate_ref, "pending")
                sys_entry["status"] = "paused"
                self.state.save(data)
                self.log.warning(
                    "[%s] 暂停点 %s 等待放行：mdkit skip %s %s %s --reason '...'",
                    system.name,
                    spec.gate_ref,
                    self.work_dir,
                    system.name,
                    spec.gate_ref,
                )
                return
            step = self.steps[spec.name]
            params = self._effective_params(system, spec)
            step_dir = self._step_dir(system.name, spec)
            st = _step_state(sys_entry, spec)

            if step.name == "manual_check" and st.get("status") in ("done", "skipped"):
                self.log.info("[%s] 跳过 %s（已放行）", system.name, spec.name)
                continue
            if step.name == "manual_check" and st.get("status") not in ("done", "skipped"):
                st["status"] = "awaiting_input"
                st["note"] = params.get("message", "等待人工/Codex 确认")
                sys_entry["status"] = "paused"
                self.log.warning(
                    "体系 %s 在 manual_check 暂停：%s", system.name, st["note"]
                )
                self.log.info(
                    "放行: mdkit skip %s %s manual_check --reason '...'",
                    self.work_dir,
                    system.name,
                )
                return

            if st.get("status") == "skipped" and st.get("released"):
                # 人工/agent 已明确放行：视为已满足，不再执行。
                self.log.info("[%s] 跳过 %s（已放行）", system.name, spec.name)
                if step.outputs and not (st.get("outputs") or {}):
                    self.log.warning(
                        "[%s] 步骤 %s 已放行但未登记任何产物，下游步骤可能缺输入",
                        system.name,
                        spec.name,
                    )
                self._register_recorded_outputs(registry, sys_entry, spec)
                continue

            try:
                input_hashes = self._check_inputs(
                    step, system, registry, spec=spec,
                    chain_prev=self._chain_prev(spec),
                )
            except InputError as exc:
                st["status"] = "failed"
                st["error"] = str(exc)
                st["finished_at"] = _now()
                sys_entry["status"] = "failed"
                self._failed_any = True
                self.log.error("[%s] %s", system.name, exc)
                self._handle_failure(data, sys_entry, spec, st, system, params)
                return

            mdp_info = step.mdp_signature(
                params, self.workflow.resolve_mdp_dir(self._builtin_mdp_dir())
            )
            signature = step_signature(
                step.name,
                step.version,
                params,
                input_hashes,
                mdp_info=mdp_info,
            )
            if (
                not self.force
                and st.get("status") == "done"
                and st.get("signature") == signature
                and self._outputs_present(st)
            ):
                self.log.info(
                    "[%s] 跳过 %s（已完成且签名一致）", system.name, spec.name
                )
                # 回填产物：否则 registry 里该逻辑名仍是预注册时“最后一个同名
                # 步骤”的路径，链式输入（em_gro 等）解析错，下游会被误判为
                # 输入变化而重算。
                self._register_recorded_outputs(registry, sys_entry, spec)
                continue
            if st.get("status") == "awaiting_input":
                self.log.info("[%s] %s 等待放行（skip/retry）", system.name, spec.name)
                return

            self.log.info(
                "[%s] 开始步骤 %s（目录: %s）", system.name, spec.name, step_dir
            )
            st["status"] = "running"
            st["started_at"] = _now()
            st["error"] = None
            st["stderr_tail"] = None
            st["note"] = None
            self.state.save(data)

            tx = Transaction(
                step_dir, stage_name=self.workflow.stage_name, safe=self.safe
            )
            resume_ctx = self._make_ctx(
                system,
                spec,
                step,
                params,
                step_dir,
                tx.stage_dir if self.safe else step_dir,
                registry,
                self.workflow.resolve_mdp_dir(self._builtin_mdp_dir()),
                choice_answer=st.get("choice_answer"),
                chain_prev=self._chain_prev(spec),
            )
            if self.resume and step.supports_resume:
                resume_cpt = self._prepare_resume_checkpoint(
                    step, resume_ctx, signature, st
                )
                if resume_cpt and not params.get("continue_cpt"):
                    params["continue_cpt"] = resume_cpt
            st["running_signature"] = signature
            self.state.save(data)
            stage = tx.begin()
            run_ctx = self._make_ctx(
                system,
                spec,
                step,
                params,
                step_dir,
                stage,
                registry,
                self.workflow.resolve_mdp_dir(self._builtin_mdp_dir()),
                choice_answer=st.get("choice_answer"),
                chain_prev=self._chain_prev(spec),
            )
            started = time.time()
            try:
                step.run(run_ctx)
                outputs_map, optional_map, in_place = run_ctx.outputs_map()
                final = tx.commit(outputs_map, optional_map, in_place)
                out_records = {}
                for logical, path in final.items():
                    out_records[logical] = output_record(path)
                    registry.set(logical, path, producer=spec.name)
                st["status"] = "done"
                st["signature"] = signature
                st["outputs"] = out_records
                st.pop("choice", None)
                st.pop("choice_answer", None)
                st["finished_at"] = _now()
                st["duration_s"] = round(time.time() - started, 1)
                st["commands"] = run_ctx.commands
                st.pop("running_signature", None)
                if step.supports_resume:
                    shutil.rmtree(
                        os.path.join(step_dir, ".resume"), ignore_errors=True
                    )
                self.state.save(data)
                self.log.info("[%s] 步骤 %s 完成（%.1fs）", system.name, spec.name, st["duration_s"])
            except ChoiceError as exc:
                tx.abort(keep_stage=True)
                st["status"] = "awaiting_input"
                st["choice"] = {
                    "question": exc.question,
                    "candidates": exc.candidates,
                }
                st["choice_answer"] = None
                st["error"] = None
                st["note"] = exc.question
                st["finished_at"] = _now()
                st["duration_s"] = round(time.time() - started, 1)
                sys_entry["status"] = "paused"
                self.state.save(data)
                self.log.warning(
                    "[%s] 步骤 %s 等待选择: %s", system.name, spec.name, exc.question
                )
                return
            except MdkitError as exc:
                tx.abort(keep_stage=True)
                st["status"] = "failed"
                st["error"] = str(exc)
                st["exit_code"] = getattr(exc, "exit_code", None)
                st["stderr_tail"] = getattr(exc, "output_tail", None)
                st["finished_at"] = _now()
                st["duration_s"] = round(time.time() - started, 1)
                self._failed_any = True
                if self._interrupted:
                    st["status"] = "interrupted"
                    sys_entry["status"] = "interrupted"
                    self.log.warning("[%s] 步骤 %s 被中断", system.name, spec.name)
                    return
                self.log.error("[%s] 步骤 %s 失败: %s", system.name, spec.name, exc)
                if run_ctx.commands:
                    self.log.error("  命令: %s", run_ctx.commands[-1])
                if st["stderr_tail"]:
                    self.log.error("  输出尾部:\n%s", st["stderr_tail"][-2000:])
                self.state.save(data)
                self._handle_failure(data, sys_entry, spec, st, system, params)
                return
            except KeyboardInterrupt:
                st["status"] = "interrupted"
                sys_entry["status"] = "interrupted"
                raise
        if sys_entry["status"] == "running":
            sys_entry["status"] = "done"
            self.log.info("===== 体系 %s 完成 =====", system.name)

    def _handle_failure(self, data, sys_entry, spec, st, system, params) -> None:
        on_failure = params.get("on_failure", "auto")
        if on_failure == "pause":
            st["status"] = "awaiting_input"
            st["note"] = st.get("error") or "步骤失败，等待人工/Codex 干预"
            sys_entry["status"] = "paused"
            self.log.warning(
                "体系 %s 在 %s 暂停等待干预；"
                "可用 mdkit retry/skip 处理后恢复",
                system.name,
                spec.name,
            )
            return
        if self.workflow.failure_policy == "stop":
            self._stop_all = True
            sys_entry["status"] = "failed"
            self.log.error("failure_policy=stop：整个运行终止")
            return
        # continue: mark remaining steps of this system as skipped.
        sys_entry["status"] = "failed"
        for later in self.workflow.steps[spec.index + 1 :]:
            if later.virtual:
                continue
            later_st = _step_state(sys_entry, later)
            if later_st.get("status") not in ("done",):
                later_st["status"] = "skipped"
                later_st["note"] = "上游步骤 %s 失败，本步骤未执行" % spec.name
        self.log.warning("体系 %s 失败，继续处理其他体系", system.name)

    def _outputs_present(self, st) -> bool:
        outputs = st.get("outputs") or {}
        if not outputs:
            return st.get("status") == "done"
        return all(os.path.exists(rec.get("path", "")) for rec in outputs.values())

    def _builtin_mdp_dir(self) -> str:
        here = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(os.path.dirname(here), "configs", "mdp")

    def _print_summary(self, data) -> None:
        total = len(self.systems_cfg.systems)
        done = sum(
            1
            for s in self.systems_cfg.systems
            if data["systems"][s.name].get("status") == "done"
        )
        self.log.info("运行摘要: %d/%d 体系完成", done, total)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
# ----------------------------------------------------------------------
# Status manipulation commands (skip / retry / rollback / clean)
# ----------------------------------------------------------------------


def _key_name(key: str) -> str:
    """步骤键（如 08_em / 100_em）还原为步骤名；旧版纯名称键原样返回。"""
    prefix, sep, rest = key.partition("_")
    if sep and rest and prefix.isdigit():
        return rest
    return key


def _resolve_step_key(steps: dict, selector: str) -> Optional[str]:
    """把用户输入的步骤定位串解析为 run_status 里的实际键。

    支持：精确键（08_em）、名称（em = 同名第一个）、名称#N（em#2）。
    """
    if selector in steps:
        return selector
    name, sep, occ = selector.partition("#")
    keys = [k for k in steps if _key_name(k) == name]
    if not sep:
        return keys[0] if keys else None
    if occ.isdigit():
        n = int(occ)
        if 1 <= n <= len(keys):
            return keys[n - 1]
    return None


def _resolve_gate_ref(gates: dict, selector: str) -> Optional[str]:
    """把虚拟门定位串解析为 gates 里的实际键。

    支持：精确门引用（manual_check#5）；纯名称（manual_check = 同名第一个
    未放行门）。显式带编号但不匹配时不猜测，避免放错门。
    """
    if selector in gates:
        return selector
    name, sep, _occ = selector.partition("#")
    refs = [k for k in gates if k.partition("#")[0] == name]
    if not refs:
        return None
    if sep:
        return None
    pending = [k for k in refs if gates.get(k) != "released"]
    return (pending or refs)[0]


def _resolve_gate_spec(gates, selector: str):
    """把虚拟门定位串解析为 workflow 里的虚拟 StepSpec。"""
    for g in gates:
        if g.gate_ref == selector:
            return g
    name, sep, _occ = selector.partition("#")
    if sep:
        return None
    for g in gates:
        if g.name == name:
            return g
    return None


def _step_state(sys_entry: dict, spec) -> dict:
    """取某步骤出现的状态；优先步骤键，兼容旧版纯名称键，缺失则创建。"""
    if spec.virtual:
        return new_step_state()
    steps = sys_entry.setdefault("steps", {})
    if spec.key in steps:
        return steps[spec.key]
    if spec.name in steps:
        return steps[spec.name]
    st = new_step_state()
    steps[spec.key] = st
    return st


def cmd_skip(run_dir: str, system_name: str, step_name: str, reason: str = "", outputs=None) -> dict:
    state = RunState(run_dir)
    with _locked(run_dir):
        data = state.load()
        if system_name not in data.get("systems", {}):
            raise ConfigError("run 中不存在体系: %s" % system_name)
        sys_entry = data["systems"][system_name]
        steps = sys_entry.get("steps", {})
        target = _resolve_step_key(steps, step_name)
        if target is None:
            gates = sys_entry.setdefault("gates", {})
            gate_ref = _resolve_gate_ref(gates, step_name)
            if gate_ref is None:
                raise ConfigError(
                    "体系 %s 中不存在步骤或虚拟门: %s（可用步骤: %s）"
                    % (system_name, step_name, ", ".join(steps))
                )
            gates[gate_ref] = "released"
            if sys_entry.get("status") in ("paused", "failed"):
                sys_entry["status"] = "running"
            state.save(data)
            return {
                "system": system_name,
                "step": gate_ref,
                "status": "released",
                "reason": reason,
            }
        st = steps[target]
        st["status"] = "skipped"
        st["released"] = True
        st["note"] = reason or "人工/Codex 跳过"
        # --output 只做合并：不带 --output 时保留原有产物记录，否则下游
        # 会因为记录被清空而解析不到本步骤的产物（链式输入尤其明显）。
        out_records = dict(st.get("outputs") or {})
        for item in outputs or []:
            if "=" not in item:
                raise ConfigError("--output 格式应为 logical=path: %s" % item)
            logical, path = item.split("=", 1)
            path = path if os.path.isabs(path) else os.path.join(run_dir, path)
            if not os.path.isfile(path):
                raise ConfigError("--output 文件不存在: %s" % path)
            out_records[logical.strip()] = output_record(path)
        st["outputs"] = out_records
        st["signature"] = None
        if sys_entry.get("status") in ("paused", "failed"):
            sys_entry["status"] = "running"
        state.save(data)
        return {"system": system_name, "step": target, "status": "skipped", "reason": st["note"]}


def cmd_retry(
    run_dir: str,
    system_name: str,
    step_name: Optional[str] = None,
    select: Optional[str] = None,
) -> dict:
    state = RunState(run_dir)
    with _locked(run_dir):
        data = state.load()
        if system_name not in data.get("systems", {}):
            raise ConfigError("run 中不存在体系: %s" % system_name)
        sys_entry = data["systems"][system_name]
        names = list(sys_entry.get("steps", {}).keys())
        wf = workflow_from_run_data(data)
        wf_gates = wf.virtual_gates() if wf else []
        spec_by_key = {s.key: s for s in wf.steps if not s.virtual} if wf else {}
        target = _resolve_step_key(sys_entry.get("steps", {}), step_name or names[0])
        gate_spec = None
        if target is None:
            gate_spec = _resolve_gate_spec(wf_gates, step_name) if step_name else None
            if gate_spec is None:
                raise ConfigError(
                    "体系 %s 中不存在步骤或虚拟门: %s（可用步骤: %s）"
                    % (system_name, step_name, ", ".join(names))
                )
            reset_index = gate_spec.index
        else:
            spec = spec_by_key.get(target)
            reset_index = spec.index if spec is not None else names.index(target)
        if select is not None:
            if target is None:
                raise ConfigError("虚拟门没有可选择的候选，--select 只能用于步骤")
            st_target = sys_entry["steps"][target]
            choice = st_target.get("choice")
            if not choice:
                raise ConfigError(
                    "步骤 %s 没有待选择的项（无 choice 记录）" % target
                )
            keys = [str(c["key"]) for c in choice.get("candidates", [])]
            if str(select) not in keys:
                raise ConfigError(
                    "选择 %r 不在候选中: %s" % (select, ", ".join(keys))
                )
            st_target["choice_answer"] = str(select)
        if target is not None:
            idx = names.index(target)
            reset_names = names[idx:]
        else:
            reset_names = [
                k
                for k in names
                if spec_by_key.get(k) is not None
                and spec_by_key[k].index > reset_index
            ]
        for name in reset_names:
            st = sys_entry["steps"][name]
            # retry 即撤销放行：清掉 released，被跳过的步骤重新回到待执行。
            st.pop("released", None)
            if st.get("status") in ("done",):
                st["status"] = "stale"
                st["note"] = "retry：需要重算"
            elif st.get("status") in (
                "failed",
                "awaiting_input",
                "interrupted",
                "skipped",
            ):
                st["status"] = "pending"
                st["note"] = "retry：重置为待执行"
        # 自动设防：重置点及之后的虚拟门重新 pending，重跑门前的步骤会再次卡门。
        gates_out = sys_entry.setdefault("gates", {})
        for g in wf_gates:
            if g.index >= reset_index:
                gates_out[g.gate_ref] = "pending"
        if sys_entry.get("status") in ("paused", "failed", "interrupted"):
            sys_entry["status"] = "pending"
        state.save(data)
        return {
            "system": system_name,
            "from": target if target is not None else (
                gate_spec.gate_ref if gate_spec else None
            ),
            "reset": reset_names,
            "select": select,
        }


def cmd_rollback(run_dir: str, system_name: str, step_name: Optional[str] = None) -> dict:
    return cmd_retry(run_dir, system_name, step_name)


def cmd_clean(
    run_dir: str,
    system_name: str,
    from_step: Optional[str] = None,
    yes: bool = False,
) -> dict:
    state = RunState(run_dir)
    with _locked(run_dir):
        data = state.load()
        if system_name not in data.get("systems", {}):
            raise ConfigError("run 中不存在体系: %s" % system_name)
        sys_entry = data["systems"][system_name]
        names = list(sys_entry.get("steps", {}).keys())
        idx = 0
        if from_step:
            target = _resolve_step_key(sys_entry.get("steps", {}), from_step)
            if target is not None:
                from_step = target
                idx = names.index(from_step)
            else:
                # 允许以虚拟门作为清理起点：清理门之后的全部步骤。
                wf = workflow_from_run_data(data)
                gate_spec = _resolve_gate_spec(
                    wf.virtual_gates() if wf else [], from_step
                )
                if gate_spec is None:
                    raise ConfigError(
                        "体系 %s 中不存在步骤或虚拟门: %s（可用步骤: %s）"
                        % (system_name, from_step, ", ".join(names))
                    )
                spec_by_key = {
                    s.key: s for s in wf.steps if not s.virtual
                } if wf else {}
                idx = len(names)
                for i, k in enumerate(names):
                    spec = spec_by_key.get(k)
                    if spec is not None and spec.index > gate_spec.index:
                        idx = i
                        break
                from_step = gate_spec.gate_ref
        removed = []
        dirs = _managed_step_dirs(run_dir, data, system_name)
        # 步骤键 -> 目录 的映射（兼容旧版纯名称键）
        step_to_dir = {}
        for k in names:
            nm = _key_name(k)
            for dk, d in dirs.items():
                if dk == k or _key_name(dk) == nm:
                    step_to_dir[k] = d
                    break
        if dirs and from_step:
            keep = set(names[idx:])
            for name in list(step_to_dir):
                if name not in keep:
                    del step_to_dir[name]
        for name in names[idx:]:
            st = sys_entry["steps"][name]
            paths = [rec.get("path", "") for rec in (st.get("outputs") or {}).values()]
            if name in step_to_dir:
                d = step_to_dir[name]
                if os.path.isdir(d) and _under(run_dir, d):
                    if yes:
                        shutil.rmtree(d)
                        removed.append(d + "/")
                    else:
                        removed.append(d + "/（待确认）")
                    continue
            for p in paths:
                if p and os.path.exists(p) and _under(run_dir, p):
                    if yes and os.path.isdir(p):
                        shutil.rmtree(p)
                        removed.append(p + "/")
                    elif yes:
                        os.remove(p)
                        removed.append(p)
                    else:
                        removed.append(p + "（待确认）")
            st["outputs"] = {}
            st["signature"] = None
            st.pop("released", None)
            if st.get("status") in ("done", "stale", "skipped"):
                st["status"] = "pending"
        if sys_entry.get("status") == "done":
            sys_entry["status"] = "pending"
        state.save(data)
        return {"system": system_name, "from": names[idx], "files": removed, "confirmed": yes}


def _managed_step_dirs(run_dir: str, data: dict, system_name: str) -> dict:
    """Recompute managed step dirs from the run's workflow, if loadable."""
    try:
        from mdkit.config import load_workflow

        wf_path = data.get("run", {}).get("workflow")
        if not wf_path or not os.path.isfile(wf_path):
            return {}
        wf = load_workflow(wf_path)
        dirs = {}
        for spec in wf.steps:
            if spec.virtual:
                continue
            dirs[spec.key] = step_dir_for(wf, run_dir, system_name, spec)
        return dirs
    except Exception:
        return {}


def system_dir_for(run_dir: str, system_name: str) -> str:
    """Return the system root without duplicating a per-system run directory."""
    root = os.path.abspath(run_dir)
    if os.path.basename(os.path.normpath(root)) == system_name:
        return root
    return os.path.join(root, system_name)


def registry_root_dir(run_dir: str, system_name: str) -> str:
    system_dir = system_dir_for(run_dir, system_name)
    return os.path.dirname(system_dir)


def step_dir_for(workflow, run_dir: str, system_name: str, spec) -> str:
    if spec.virtual:
        return None
    system_dir = system_dir_for(run_dir, system_name)
    if workflow.layout == "flat":
        base = system_dir
    else:
        base = os.path.join(system_dir, "%02d_%s" % (spec.key_index, spec.name))
    if spec.dir:
        if "/" in spec.dir or "\\" in spec.dir:
            raise ConfigError("步骤 dir 不能包含路径分隔符: %s" % spec.dir)
        base = os.path.join(system_dir, spec.dir)
    return base


class _locked:
    def __init__(self, run_dir: str):
        self.lock = RunLock(run_dir)

    def __enter__(self):
        self.lock.acquire(timeout=0.0)
        return self

    def __exit__(self, *exc):
        self.lock.release()


def _under(root: str, path: str) -> bool:
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    return path == root or path.startswith(root + os.sep)


def effective_params(workflow, steps, system, spec) -> dict:
    """Merge workflow defaults + step params + system overrides."""
    merged = {
        k: v
        for k, v in workflow.defaults.items()
        if k in steps[spec.name].param_schema
    }
    merged.update(spec.params)
    merged.update(system.overrides.get(spec.name, {}))
    on_failure = merged.pop("on_failure", "auto")
    if on_failure not in ("auto", "pause"):
        raise ConfigError(
            "步骤 %s 的 on_failure 必须是 auto 或 pause: %r"
            % (spec.name, on_failure)
        )
    validated = steps[spec.name].validate_params(merged)
    validated["on_failure"] = on_failure
    return validated
