"""Energy minimization, NVT/NPT equilibration and production MD."""

from __future__ import annotations

import glob
import os
import shlex

from mdkit.cliargs import merge_cli_options
from mdkit.exceptions import StepError
from mdkit.steps.base import Step


class _SimulationStep(Step):
    """Shared grompp + mdrun behaviour."""

    param_schema = {
        "mdp": {"type": str, "default": "md"},
        "mdp_overrides": {"type": dict, "default": {}},
        "maxwarn": {"type": int, "default": 5},
        "verbose": {"type": bool, "default": False},
        "nt": {"type": int, "default": None},
        "gpu_id": {"type": str, "default": ""},
        "rdd": {"type": str, "default": ""},
        "extra_args": {"type": str, "default": ""},
        "grompp_args": {"type": str, "default": ""},
        "continue_cpt": {"type": str, "default": ""},
        "timeout": {"type": float, "default": None},
    }
    env_requirements = ["gmx"]
    mdp_file = "md.mdp"

    def mdp_signature(self, params: dict, mdp_dir: str):
        """mdp provenance: template path + content hash + rendered overrides."""
        from mdkit.mdp import resolve_template, sha256_text

        spec = params.get("mdp")
        if not spec:
            return None
        template = resolve_template(spec, mdp_dir)
        with open(template, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        overrides = params.get("mdp_overrides") or {}
        return {
            "template": os.path.abspath(template),
            "template_sha256": sha256_text(text),
            "overrides": {str(k): str(v) for k, v in overrides.items()},
        }

    def run(self, ctx) -> None:
        self.execute(ctx)

    def actions(self, ctx):
        """先渲染 mdp（落在步骤目录、登记为输出），再执行 grompp/mdrun。"""
        mdp = ctx.mdp_action(
            ctx.params["mdp"], ctx.params["mdp_overrides"], self._mdp_name()
        )
        return [mdp] + list(super().actions(ctx))

    def _mdp_name(self) -> str:
        return self.mdp_file

    def _mdrun_args(self, ctx, deffnm: str, tpr: str) -> list:
        base = ["mdrun", "-deffnm", deffnm, "-s", tpr]
        if ctx.params["verbose"]:
            base.append("-v")
        if ctx.params.get("nt"):
            base += ["-nt", str(ctx.params["nt"])]
        if ctx.params.get("gpu_id"):
            base += ["-gpu_id", ctx.params["gpu_id"]]
        if ctx.params.get("rdd"):
            base += ["-rdd", ctx.params["rdd"]]
        extra = ctx.params.get("extra_args") or ""
        if ctx.params.get("continue_cpt"):
            base += ["-cpi", ctx.params["continue_cpt"]]
        return merge_cli_options(base, shlex.split(extra))

    def _grompp_extra_args(self, ctx) -> list:
        """Parse grompp-only args, resolving templates and path globs.

        Path placeholders use the same names as generated shell variables:
        ``{SYSTEM}``, ``{WORK_DIR}``, ``{SYSTEM_DIR}`` and ``{STEP_DIR}``.
        Relative paths are interpreted from the grompp process cwd.
        """
        raw = ctx.params.get("grompp_args") or ""
        if not raw:
            return []
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            raise StepError("步骤 %s 的 grompp_args 无法解析: %s" % (self.name, exc))

        replacements = {
            "{SYSTEM}": ctx.system.name,
            "{WORK_DIR}": ctx.work_dir,
            "{SYSTEM_DIR}": ctx.system_dir,
            "{STEP_DIR}": ctx.step_dir,
            # 旧工作流兼容；新工作流统一使用上面的脚本同名变量。
            "{system}": ctx.system.name,
        }
        resolved = []
        for token in tokens:
            for placeholder, value in replacements.items():
                token = token.replace(placeholder, value)
            token = os.path.expanduser(token)
            is_path = (
                glob.has_magic(token)
                or os.sep in token
                or token.startswith(".")
            )
            if not is_path:
                resolved.append(token)
                continue
            if not os.path.isabs(token):
                token = os.path.join(ctx.cwd, token)
            token = os.path.normpath(token)
            if glob.has_magic(token):
                matches = sorted(glob.glob(token))
                if len(matches) > 1:
                    raise StepError(
                        "步骤 %s 的 grompp_args 路径模式匹配到多个文件: %s -> %s"
                        % (self.name, token, ", ".join(matches))
                    )
                if matches:
                    token = matches[0]
                elif not ctx.dry_run:
                    raise StepError(
                        "步骤 %s 的 grompp_args 路径模式未匹配到文件: %s"
                        % (self.name, token)
                    )
            resolved.append(token)
        return resolved

    def _grompp(self, ctx, tpr, mdp_name, *extra_pairs):
        argv = [
            "grompp",
            "-maxwarn",
            str(ctx.params["maxwarn"]),
            "-f",
            ctx.mdp_path(mdp_name),
            "-p",
            ctx.get_input("ions_top"),
            "-o",
            tpr,
        ]
        for i in range(0, len(extra_pairs), 2):
            argv += [extra_pairs[i], extra_pairs[i + 1]]
        # Same-option values supplied here replace the generated defaults.
        return merge_cli_options(argv, self._grompp_extra_args(ctx))


class EmStep(_SimulationStep):
    name = "em"
    version = "26.1213.2"
    description = "能量最小化"
    inputs = ["ions_gro", "ions_top"]
    chain_inputs = {"em_gro": "ions_gro"}
    mdp_file = "minim.mdp"
    param_schema = dict(_SimulationStep.param_schema)
    param_schema["mdp"] = {"type": str, "default": "minim"}
    outputs = [
        ("em_tpr", "{system}_em.tpr", False),
        ("em_gro", "{system}_em.gro", False),
        ("em_edr", "{system}_em.edr", False),
        ("em_log", "{system}_em.log", False),
        ("em_cpt", "{system}_em.cpt", True),
    ]

    def build_commands(self, ctx):
        gro_in = ctx.chain_input("em_gro", "ions_gro")
        tpr = ctx.register_output("em_tpr", "%s_em.tpr" % ctx.system.name)
        for logical, suffix, optional in (
            ("em_gro", "gro", False),
            ("em_edr", "edr", False),
            ("em_log", "log", False),
            ("em_cpt", "cpt", True),
        ):
            ctx.register_output(
                logical, "%s_em.%s" % (ctx.system.name, suffix), optional=optional
            )
        grompp = self._grompp(ctx, tpr, self.mdp_file, "-c", gro_in, "-r", gro_in)
        mdrun = self._mdrun_args(ctx, "%s_em" % ctx.system.name, tpr)
        to = ctx.params.get("timeout")
        return [("gmx", grompp, None, to), ("gmx", mdrun, None, to)]


class NvtStep(_SimulationStep):
    name = "nvt"
    version = "26.1213.2"
    description = "NVT 平衡"
    inputs = ["em_gro", "ions_top"]
    chain_inputs = {"nvt_gro": "em_gro"}
    param_schema = dict(_SimulationStep.param_schema)
    param_schema["mdp"] = {"type": str, "default": "nvt"}
    mdp_file = "nvt.mdp"
    outputs = [
        ("nvt_tpr", "{system}_nvt.tpr", False),
        ("nvt_gro", "{system}_nvt.gro", False),
        ("nvt_edr", "{system}_nvt.edr", False),
        ("nvt_log", "{system}_nvt.log", False),
        ("nvt_cpt", "{system}_nvt.cpt", False),
        ("nvt_xtc", "{system}_nvt.xtc", True),
        ("nvt_trr", "{system}_nvt.trr", True),
    ]

    def build_commands(self, ctx):
        gro_in = ctx.chain_input("nvt_gro", "em_gro")
        tpr = ctx.register_output("nvt_tpr", "%s_nvt.tpr" % ctx.system.name)
        for logical, suffix, optional in (
            ("nvt_gro", "gro", False),
            ("nvt_edr", "edr", False),
            ("nvt_log", "log", False),
            ("nvt_cpt", "cpt", False),
            ("nvt_xtc", "xtc", True),
            ("nvt_trr", "trr", True),
        ):
            ctx.register_output(
                logical, "%s_nvt.%s" % (ctx.system.name, suffix), optional=optional
            )
        grompp = self._grompp(ctx, tpr, self.mdp_file, "-c", gro_in, "-r", gro_in)
        mdrun = self._mdrun_args(ctx, "%s_nvt" % ctx.system.name, tpr)
        to = ctx.params.get("timeout")
        return [("gmx", grompp, None, to), ("gmx", mdrun, None, to)]


class NptStep(_SimulationStep):
    name = "npt"
    version = "26.1213.2"
    description = "NPT 平衡"
    inputs = ["nvt_gro", "nvt_cpt", "ions_top"]
    chain_inputs = {"npt_gro": "nvt_gro", "npt_cpt": "nvt_cpt"}
    param_schema = dict(_SimulationStep.param_schema)
    param_schema["mdp"] = {"type": str, "default": "npt"}
    mdp_file = "npt.mdp"
    outputs = [
        ("npt_tpr", "{system}_npt.tpr", False),
        ("npt_gro", "{system}_npt.gro", False),
        ("npt_edr", "{system}_npt.edr", False),
        ("npt_log", "{system}_npt.log", False),
        ("npt_cpt", "{system}_npt.cpt", False),
        ("npt_xtc", "{system}_npt.xtc", True),
        ("npt_trr", "{system}_npt.trr", True),
    ]

    def build_commands(self, ctx):
        gro_in = ctx.chain_input("npt_gro", "nvt_gro")
        cpt_in = ctx.chain_input("npt_cpt", "nvt_cpt")
        tpr = ctx.register_output("npt_tpr", "%s_npt.tpr" % ctx.system.name)
        for logical, suffix, optional in (
            ("npt_gro", "gro", False),
            ("npt_edr", "edr", False),
            ("npt_log", "log", False),
            ("npt_cpt", "cpt", False),
            ("npt_xtc", "xtc", True),
            ("npt_trr", "trr", True),
        ):
            ctx.register_output(
                logical, "%s_npt.%s" % (ctx.system.name, suffix), optional=optional
            )
        grompp = self._grompp(
            ctx, tpr, self.mdp_file, "-c", gro_in, "-r", gro_in, "-t", cpt_in
        )
        mdrun = self._mdrun_args(ctx, "%s_npt" % ctx.system.name, tpr)
        to = ctx.params.get("timeout")
        return [("gmx", grompp, None, to), ("gmx", mdrun, None, to)]


class MdStep(_SimulationStep):
    name = "md"
    version = "26.1213.2"
    description = "生产 MD 模拟"
    supports_resume = True
    inputs = ["npt_gro", "npt_cpt", "ions_top"]
    chain_inputs = {"md_gro": "npt_gro"}
    param_schema = dict(_SimulationStep.param_schema)
    mdp_file = "md.mdp"
    outputs = [
        ("md_tpr", "{system}_md.tpr", False),
        ("md_gro", "{system}_md.gro", False),
        ("md_edr", "{system}_md.edr", False),
        ("md_log", "{system}_md.log", False),
        ("md_cpt", "{system}_md.cpt", False),
        ("md_xtc", "{system}_md.xtc", True),
    ]

    def build_commands(self, ctx):
        gro_in = ctx.chain_input("md_gro", "npt_gro")
        cpt_in = ctx.get_input("npt_cpt")
        tpr = ctx.register_output("md_tpr", "%s_md.tpr" % ctx.system.name)
        for logical, suffix, optional in (
            ("md_gro", "gro", False),
            ("md_edr", "edr", False),
            ("md_log", "log", False),
            ("md_cpt", "cpt", False),
            ("md_xtc", "xtc", True),
        ):
            ctx.register_output(
                logical, "%s_md.%s" % (ctx.system.name, suffix), optional=optional
            )
        grompp = self._grompp(ctx, tpr, self.mdp_file, "-c", gro_in, "-t", cpt_in)
        mdrun = self._mdrun_args(ctx, "%s_md" % ctx.system.name, tpr)
        to = ctx.params.get("timeout")
        return [("gmx", grompp, None, to), ("gmx", mdrun, None, to)]

    def find_resume_checkpoint(self, ctx):
        deffnm = "%s_md.cpt" % ctx.system.name
        candidates = (
            ctx.path(deffnm),
            os.path.join(ctx.step_dir, ".resume", deffnm),
        )
        for path in candidates:
            if os.path.isfile(path):
                return path
        return None
