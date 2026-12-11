"""Live mdrun progress parsing from step logs."""

from __future__ import annotations

import logging
import os
import re

_log = logging.getLogger("mdkit")

_TAIL_BYTES = 4 * 1024


def _read_tail(path: str, max_bytes: int = _TAIL_BYTES) -> str:
    """Read the tail of a file without scanning it from the beginning.

    mdrun 的进度文件在模拟期间持续增长，每次 ``ctl status`` 都把整个
    文件从头读一遍会浪费 IO/CPU；最后的进度行永远在文件末尾附近，
    受限尾部读取就足够了。
    """
    try:
        size = os.path.getsize(path)
        if size <= 0:
            return ""
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read()
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def step_progress(workflow, run_dir: str, system_name: str, step_name: str):
    """Current mdrun step/time from the live log, plus nsteps for a percentage.

    只读取日志做展示，任何意外都不应让 status 失败；但内部只捕
    ``OSError``/``ValueError``，其余异常记录日志后返回 None，避免
    「静默返回 None」把真实错误藏起来（排查进度问题时会误导）。
    """
    try:
        from mdkit.runner import step_dir_for

        spec = workflow.step_by_key(step_name) or workflow.step_by_name(step_name)
        if spec is None:
            return None
        step_dir = step_dir_for(workflow, run_dir, system_name, spec)
        remaining = None
        # mdrun 输出文件按步骤名（em/nvt/npt/md）命名，而不是步骤键（08_em/14_md）。
        out_name = "%s_%s.mdrun.out" % (system_name, spec.name)
        out_candidates = (
            os.path.join(step_dir, out_name),
            os.path.join(step_dir, ".stage", out_name),
        )
        out = next((path for path in out_candidates if os.path.isfile(path)), None)
        if out:
            for line in _read_tail(out).splitlines():
                low = line.lower()
                if (
                    "remaining wall clock time" in low
                    or "will finish" in low
                    or "finish" in low
                ):
                    remaining = line.strip()
        log_name = "%s_%s.log" % (system_name, spec.name)
        log_candidates = (
            os.path.join(step_dir, log_name),
            os.path.join(step_dir, ".stage", log_name),
        )
        log = next((path for path in log_candidates if os.path.isfile(path)), None)
        if not log:
            if remaining is None:
                return None
            return {
                "step": None,
                "time_ps": None,
                "nsteps": None,
                "percent": None,
                "remaining": remaining,
            }
        last = None
        in_table = False
        for line in _read_tail(log).splitlines():
            if "Step" in line and "Time" in line:
                in_table = True
                continue
            if in_table:
                m = re.match(r"^\s*(\d+)\s+([0-9.eE+-]+)\s*$", line)
                if m:
                    last = (int(m.group(1)), float(m.group(2)))
                else:
                    in_table = False
        if not last:
            if remaining is None:
                return None
            return {
                "step": None,
                "time_ps": None,
                "nsteps": None,
                "percent": None,
                "remaining": remaining,
            }
        nsteps = None
        names = (
            "%s.mdp" % spec.name,
            "minim.mdp",
            "nvt.mdp",
            "npt.mdp",
            "md.mdp",
            "ions.mdp",
        )
        for base in (step_dir, os.path.join(step_dir, ".stage")):
            for name in names:
                p = os.path.join(base, name)
                if os.path.isfile(p):
                    try:
                        with open(p, "r", encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                m = re.match(r"^\s*nsteps\s*=\s*(\d+)", line)
                                if m:
                                    nsteps = int(m.group(1))
                    except OSError as exc:
                        _log.debug("读取 mdp 失败（忽略）: %s", exc)
                    if nsteps:
                        break
            if nsteps:
                break
        percent = (100.0 * last[0] / nsteps) if nsteps else None
        return {
            "step": last[0],
            "time_ps": last[1],
            "nsteps": nsteps,
            "percent": percent,
            "remaining": remaining,
        }
    except (OSError, ValueError) as exc:
        _log.debug("解析 mdrun 进度失败（忽略）: %s", exc)
        return None
    except Exception as exc:
        _log.warning("解析 mdrun 进度时出现意外错误: %s", exc, exc_info=True)
        return None
