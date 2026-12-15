"""Step base class and the StepContext injected into every step."""

from __future__ import annotations

import os
import shlex
import sys
from typing import Dict, List, Optional

from mdkit import mdp as mdp_mod
from mdkit.exceptions import ConfigError, StepError


class Step:
    """Interface every mdkit step must implement.

    Subclasses declare:
      name            unique step name
      version         step implementation version (part of signatures)
      description     human-readable description
      inputs          logical input names
      outputs         list of (logical_name, filename_template, optional)
      chain_inputs    {本步骤输出逻辑名: 首次出现时的默认输入逻辑名}
                      同名步骤多次出现时，后续出现自动改接上一个出现的输出
      param_schema    parameter name -> {type, default, choices}
      env_requirements  tools required by this step (checked by ``doctor``)

    ``run(ctx)`` performs the work. Steps must never ``os.chdir`` or mutate
    global state; all file writes happen inside ``ctx.cwd`` (the stage dir).
    """

    name: str = ""
    version: str = ""
    description: str = ""
    inputs: List[str] = []
    optional_inputs: List[str] = []
    outputs: List[tuple] = []
    chain_inputs: Dict[str, str] = {}
    param_schema: Dict[str, dict] = {}
    env_requirements: List[str] = []
    # 额外参数是否透传到本步骤的每条 gmx 命令。
    # 透传步骤（box/solvate/em/nvt/npt/md/index/traj_correct）声明 True，
    # 其余步骤默认忽略 extra_args（接受但不使用）。
    passthrough_extra_args: bool = False
    supports_resume: bool = False

    def validate_params(self, params: dict) -> dict:
        """Merge defaults, type-check, reject unknown parameters."""
        merged = {}
        for pname, spec in self.param_schema.items():
            if pname in params:
                merged[pname] = self._coerce(pname, params[pname], spec)
            elif "default" in spec:
                merged[pname] = spec["default"]
            else:
                raise ConfigError("步骤 %s 缺少必要参数: %s" % (self.name, pname))
        for pname in params:
            if pname == "extra_args":
                # 所有步骤都接受额外参数；未在 param_schema 声明的步骤
                # 视为忽略（不进入 validated params，不参与步骤签名）。
                continue
            if pname not in self.param_schema:
                raise ConfigError("步骤 %s 未知参数: %s" % (self.name, pname))
        return merged

    def _extra_args_argv(self, ctx: "StepContext") -> list:
        """解析本步骤的 extra_args（未指定则为空列表）。"""
        return shlex.split(ctx.params.get("extra_args") or "")

    def resolve_inputs(self, system, registry=None, chain_prev: bool = False) -> list:
        """Logical input names this step will consume (may be system-specific).

        ``registry`` is passed when available (runner, plan) so steps can
        choose between optional/candidate inputs based on what is present.

        同名步骤多次出现时，若 registry 中已有本步骤上一次的输出
        （chain_inputs 里声明的逻辑名），且当前是后续出现（chain_prev），
        输入自动替换为该输出，实现 steep→cg→… 这类链式工作流。
        首次出现的步骤即使重跑也始终使用默认输入，避免引用自身旧输出
        导致签名漂移、每次运行都重算。
        """
        inputs = list(self.inputs) + list(self.optional_inputs)
        if registry is None:
            return inputs
        for own, fresh in (self.chain_inputs or {}).items():
            if chain_prev and fresh in inputs and registry.get(own):
                inputs = [own if i == fresh else i for i in inputs]
        return inputs

    def mdp_signature(self, params: dict, mdp_dir: str):
        """Return mdp provenance for the step signature, or None."""
        return None

    def find_resume_checkpoint(self, ctx: "StepContext") -> Optional[str]:
        """Return a checkpoint path usable to continue this step, if any."""
        return None

    def resolve_inputs_for(
        self,
        system,
        registry=None,
        *,
        step_spec=None,
        workflow=None,
        chain_prev: bool = False,
    ) -> list:
        """Resolve inputs with workflow context when a step needs it."""
        if self.chain_inputs:
            return self.resolve_inputs(
                system, registry, chain_prev=chain_prev
            )
        return self.resolve_inputs(system, registry)

    def _coerce(self, pname, value, spec):
        if value is None and spec.get("default") is None:
            return None
        ptype = getattr(spec.get("type"), "__name__", str(spec.get("type")))
        if ptype == "str" and not isinstance(value, str):
            value = str(value)
        if ptype == "int":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ConfigError("步骤 %s 参数 %s 必须是整数" % (self.name, pname))
        elif ptype == "float":
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ConfigError("步骤 %s 参数 %s 必须是数字" % (self.name, pname))
        elif ptype == "bool":
            if isinstance(value, bool):
                pass
            elif isinstance(value, str):
                value = value.lower() in ("true", "yes", "1", "on")
            else:
                raise ConfigError("步骤 %s 参数 %s 必须是布尔值" % (self.name, pname))
        elif ptype == "list":
            if isinstance(value, str):
                value = [v.strip() for v in value.split(",") if v.strip()]
            if not isinstance(value, list):
                raise ConfigError("步骤 %s 参数 %s 必须是列表" % (self.name, pname))
        elif ptype == "dict":
            if not isinstance(value, dict):
                raise ConfigError("步骤 %s 参数 %s 必须是映射" % (self.name, pname))
        elif ptype == "path":
            value = os.path.abspath(os.path.expanduser(str(value)))
        choices = spec.get("choices")
        if choices and value not in choices:
            raise ConfigError(
                "步骤 %s 参数 %s 取值必须为 %s" % (self.name, pname, choices)
            )
        return value

    def build_commands(self, ctx: "StepContext") -> list:
        """Return the external commands this step would run.

        Each item: (kind, argv, stdin_text), kind in ("gmx", "cmd").
        Used by ``preview`` (dry-run) and by ``run`` to execute.
        """
        return []

    def exec_commands(self, ctx: "StepContext") -> None:
        """Execute the commands built by ``build_commands``."""
        for item in self.render_commands(ctx):
            self.run_command(ctx, item)

    def run_command(self, ctx: "StepContext", item):
        kind, argv, stdin, timeout = item
        tee_path = _mdrun_tee(ctx, argv) if kind == "gmx" else None
        if kind == "gmx":
            result = ctx.run_gmx(
                argv,
                stdin_text=stdin,
                timeout=timeout,
                tee_path=tee_path,
            )
        else:
            result = ctx.run_cmd(argv, stdin_text=stdin, timeout=timeout)
        record = dict(result or {})
        record.update(
            {
                "kind": kind,
                "argv": list(argv),
                "stdin": stdin,
                "tee_path": tee_path,
            }
        )
        ctx.command_results.append(record)
        return result

    def actions(self, ctx: "StepContext") -> list:
        """本步骤的有序动作，供 ``execute`` 与 ``plan`` 脚本共用。

        - ``("gmx"|"cmd", argv, stdin, timeout)``：外部命令
        - ``("py", func, args, kwargs)``：纯 Python 处理。``func`` 必须是
          模块级独立函数，参数只用路径/字符串/数字/列表/字典这类可
          序列化值，这样脚本才能按同样的调用把它写出来。
        """
        return [tuple(item) for item in self.render_commands(ctx)]

    def execute(self, ctx: "StepContext"):
        """执行 ``actions``；返回最后一个非 None 的纯 Python 动作结果。

        需要产物统计的步骤（如 complex_merge）用它拿到合并信息；
        ``dry_run`` 下不执行，返回 None。
        """
        result = None
        for action in self.actions(ctx):
            if action[0] == "py":
                _kind, func, args, kwargs = action
                if not ctx.dry_run:
                    value = func(*args, **kwargs)
                    if value is not None:
                        result = value
            else:
                self.run_command(ctx, action)
        return result

    def render_commands(self, ctx: "StepContext") -> list:
        """``build_commands`` 的结果，补上透传的 extra_args 与超时。

        ``exec_commands``（真实运行）与 ``plan``（生成脚本）共用这一份，
        保证 plan 展示的命令与真正执行的一致（此前 plan 漏掉
        ``passthrough_extra_args``，如 box 的 ``extra_args: -nb cpu``）。
        """
        out = []
        for item in self.build_commands(ctx):
            kind, argv, stdin = item[0], item[1], item[2]
            timeout = item[3] if len(item) > 3 else None
            if kind == "gmx" and self.passthrough_extra_args:
                argv = list(argv) + self._extra_args_argv(ctx)
            out.append((kind, list(argv), stdin, timeout))
        return out

    def preview(self, ctx: "StepContext") -> None:
        """Dry-run preview; prints the commands the step would run."""
        from mdkit.gmx import CommandRunner

        ctx.log.info("[preview] 步骤 %s -> 目录 %s", self.name, ctx.step_dir)
        commands = self.render_commands(ctx)
        if not commands:
            ctx.log.info("  （纯内部处理，无外部命令）")
            return
        for kind, argv, stdin, _timeout in commands:
            prefix = "gmx " if kind == "gmx" else ""
            line = prefix + CommandRunner.quote(argv)
            if stdin:
                line += "   <<< %r" % stdin.strip()
            ctx.log.info("  $ %s", line)

    def run(self, ctx: "StepContext") -> None:
        # 子类必须实现；用 actions() 声明步骤可直接调用 self.execute(ctx)。
        raise NotImplementedError("%s.run() 未实现" % self.name)


class StepContext:
    """Runtime context handed to every step."""

    def __init__(
        self,
        *,
        system,
        step: Step,
        spec=None,
        params: dict,
        step_dir: str,
        cwd: str,
        registry,
        cmd,
        log,
        mdp_dir: str,
        dry_run: bool = False,
        force: bool = False,
        run_dir: str = "",
        workflow=None,
        steps=None,
        choice_answer=None,
        chain_prev: bool = False,
    ):
        self.system = system
        self.step = step
        self.spec = spec
        self.params = params
        self.step_dir = os.path.abspath(step_dir)
        self.cwd = os.path.abspath(cwd)
        self.registry = registry
        self.cmd = cmd
        self.log = log
        self.mdp_dir = mdp_dir
        self.dry_run = dry_run
        self.force = force
        self.run_dir = os.path.abspath(run_dir)
        self.workflow = workflow
        self.steps = steps
        self.choice_answer = choice_answer
        self.chain_prev = chain_prev
        self._outputs: Dict[str, str] = {}
        self._optional: Dict[str, bool] = {}
        self._in_place: set = set()
        self.commands: List[str] = []
        self.command_results: list = []

    # -- files -----------------------------------------------------------
    @property
    def work_dir(self) -> str:
        """工作目录基址，与生成脚本中的 ``WORK_DIR`` 同义。"""
        root = os.path.abspath(self.run_dir)
        if os.path.basename(os.path.normpath(root)) == self.system.name:
            return os.path.dirname(root)
        return root

    @property
    def system_dir(self) -> str:
        """单体系运行根目录，与生成脚本中的 ``SYSTEM_DIR`` 同义。"""
        root = os.path.abspath(self.run_dir)
        if os.path.basename(os.path.normpath(root)) == self.system.name:
            return root
        return os.path.join(root, self.system.name)

    def path(self, rel: str) -> str:
        return os.path.join(self.cwd, rel)

    def register_output(
        self,
        logical: str,
        rel: str,
        optional: bool = False,
        in_place: bool = False,
    ) -> str:
        """Declare a step output and return its absolute path.

        ``rel`` is relative to ``cwd``（运行时即 stage 目录）。``in_place``
        表示该文件直接写在 ``step_dir`` 下（渲染后的 mdp 属于这类），
        ``Transaction.commit`` 只校验它存在、不做搬移。
        """
        base = self.step_dir if in_place else self.cwd
        if os.path.isabs(rel):
            rel = os.path.relpath(rel, base)
        self._outputs[logical] = rel
        self._optional[logical] = bool(optional)
        if in_place:
            self._in_place.add(logical)
        return os.path.join(base, rel)

    def get_input(self, logical: str) -> str:
        return self.registry.require(logical, for_step=self.step.name)

    def chain_input(self, own: str, fresh: str) -> str:
        """链式输入：后续出现的同名步骤取上一次输出，首次出现取默认输入。"""
        if (
            self.chain_prev
            and self.registry is not None
            and self.registry.get(own)
        ):
            return self.get_input(own)
        return self.get_input(fresh)

    def copy_input(self, logical: str, rel: str) -> str:
        src = self.get_input(logical)
        dst = self.path(rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(src, "rb") as fh_in, open(dst, "wb") as fh_out:
            fh_out.write(fh_in.read())
        return dst

    def remove_temp(self, rel: str) -> None:
        target = os.path.abspath(self.path(rel))
        if not target.startswith(self.cwd + os.sep):
            raise StepError("禁止删除工作目录之外的文件: %s" % target)
        if os.path.isfile(target):
            os.remove(target)
        elif os.path.isdir(target):
            import shutil

            shutil.rmtree(target)

    # -- commands --------------------------------------------------------
    def run_gmx(
        self,
        args: List[str],
        stdin_text: Optional[str] = None,
        timeout=None,
        tee_path: Optional[str] = None,
    ):
        self.commands.append("gmx " + " ".join(args))
        return self.cmd.run_gmx(
            args,
            stdin_text=stdin_text,
            cwd=self.cwd,
            timeout=timeout,
            tee_path=tee_path,
        )

    def run_cmd(
        self,
        argv: List[str],
        stdin_text: Optional[str] = None,
        timeout=None,
        tee_path: Optional[str] = None,
    ):
        self.commands.append(" ".join(argv))
        return self.cmd.run(
            argv,
            stdin_text=stdin_text,
            cwd=self.cwd,
            timeout=timeout,
            tee_path=tee_path,
        )

    # -- mdp -------------------------------------------------------------
    def mdp_path(self, rel: str) -> str:
        """Rendered mdp 的位置（写在 step_dir 下，不随 stage 搬移）。"""
        return os.path.join(self.step_dir, rel)

    def render_mdp(self, mdp_spec: str, overrides: Optional[dict], rel: str):
        """Render the step's mdp into the step dir and register it as output.

        渲染结果本身就是步骤产物（记录了本次真正使用的参数），因此直接
        落在步骤目录、登记为 ``in_place`` 输出，grompp 也从这里读取。
        ``dry_run``（plan）只计算元数据，不写文件。
        """
        template = mdp_mod.resolve_template(mdp_spec, self.mdp_dir)
        out = self.register_output("mdp", rel, in_place=True)
        if self.dry_run:
            return out, mdp_mod.mdp_metadata(template, overrides)
        return out, mdp_mod.render_mdp(template, overrides, out)

    def mdp_action(self, mdp_spec: str, overrides: Optional[dict], rel: str):
        """渲染 mdp 的动作，供 ``actions`` 声明（脚本里是模块级函数调用）。"""
        template = mdp_mod.resolve_template(mdp_spec, self.mdp_dir)
        out = self.register_output("mdp", rel, in_place=True)
        return ("py", mdp_mod.render_mdp, (template, overrides, out), {})

    # -- outputs ---------------------------------------------------------
    def outputs_map(self):
        return dict(self._outputs), dict(self._optional), set(self._in_place)

    def output_path(self, logical: str) -> str:
        """已登记输出的绝对路径（未登记则返回空串）。"""
        rel = self._outputs.get(logical)
        if rel is None:
            return ""
        base = self.step_dir if logical in self._in_place else self.cwd
        return os.path.join(base, rel)

    def step_params(self, step_name: str) -> Optional[dict]:
        """Effective parameters of another workflow step (or None)."""
        if self.workflow is None or self.steps is None:
            return None
        spec = self.workflow.step_by_name(step_name)
        if spec is None or step_name not in self.steps:
            return None
        from mdkit.runner import effective_params

        return effective_params(self.workflow, self.steps, self.system, spec)


def _mdrun_tee(ctx: "StepContext", argv: List[str]) -> Optional[str]:
    """Live mdrun -v output goes to <stage>/<deffnm>.mdrun.out for status."""
    if argv and argv[0] == "mdrun" and "-deffnm" in argv:
        deffnm = argv[argv.index("-deffnm") + 1]
        return ctx.path(deffnm + ".mdrun.out")
    return None


def action_record(action, cwd: str = "") -> dict:
    """把 ``Step.actions`` 的一项转成可 JSON 序列化的记录（plan 用）。

    外部步骤的模块名（``mdkit_external_*``）在新进程里无法按名导入，
    因此改用 ``module_file`` 记录其文件路径。
    """
    if action[0] == "py":
        _kind, func, args, kwargs = action
        module = getattr(func, "__module__", "") or ""
        rec = {
            "kind": "py",
            "func": func.__name__,
            "args": list(args),
            "kwargs": dict(kwargs),
        }
        if module.startswith("mdkit_external_"):
            rec["module_file"] = getattr(sys.modules.get(module), "__file__", "")
        else:
            rec["module"] = module
        return rec
    kind, argv, stdin, timeout = action
    return {
        "kind": kind,
        "argv": list(argv),
        "stdin": stdin,
        "timeout": timeout,
        "cwd": cwd,
    }
