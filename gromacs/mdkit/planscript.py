"""Render a ``mdkit plan`` result as an executable bash script.

脚本按步骤分段，依次给出目录准备、mdp 渲染/纯 Python 处理、外部命令与
输出提交，命令形态与 ``mdkit run`` 实际执行的一致（同一个 ``actions``
序列）。脚本不写 ``run_status.json``、不参与签名与断点续跑，只适合
人工逐步执行或改造成自己的流程。
"""

from __future__ import annotations

import json
import os
import shlex
from typing import List, Optional

from mdkit import __version__


def _q(value) -> str:
    return shlex.quote(str(value))


def _argv(argv: List[str]) -> str:
    return " ".join(_q(a) for a in argv)


def _module_of(action: dict) -> str:
    """动作记录里的模块标识（内部步骤是模块名，外部步骤是文件路径）。"""
    return action.get("module") or action.get("module_file") or ""


def _py_call(action: dict) -> str:
    args = json.dumps(action["args"], ensure_ascii=False)
    line = '"$PY" -m mdkit.call %s %s --args %s' % (
        _q(_module_of(action)),
        _q(action["func"]),
        _q(args),
    )
    if action.get("kwargs"):
        line += " --kwargs %s" % _q(
            json.dumps(action["kwargs"], ensure_ascii=False)
        )
    return line


def _mdrun_tee(argv: List[str], cwd: str) -> Optional[str]:
    """与 ``mdkit.steps.base._mdrun_tee`` 同口径：mdrun 的实时输出落盘。"""
    if argv and argv[0] == "mdrun" and "-deffnm" in argv:
        deffnm = argv[argv.index("-deffnm") + 1]
        return "%s/%s.mdrun.out" % (cwd, deffnm)
    return None


def _cmd_lines(action: dict) -> List[str]:
    argv = action["argv"]
    prefix = "gmx " if action["kind"] == "gmx" else ""
    command = prefix + _argv(argv)
    if action.get("stdin"):
        # %b 让 JSON 里的 \n 变回换行（printf 不解释 %s 的转义）
        command = "printf '%%b' %s | %s" % (_q(action["stdin"]), command)
    tee = _mdrun_tee(argv, action["cwd"]) if action["kind"] == "gmx" else None
    if tee:
        # 保留 mdrun 实时输出便于查看；脚本运行没有 run_status.json，
        # mdkit status 不适用于脚本产生的目录
        command = "%s 2>&1 | tee %s" % (command, _q(tee))
    return ['( cd %s && %s )' % (_q(action["cwd"]), command)]


def _commit_lines(step: dict) -> List[str]:
    """把 stage 里的输出搬到步骤目录（in_place 输出已在步骤目录）。"""
    lines = []
    stage = "%s/%s" % (step["dir"], step.get("stage_name") or ".stage")
    for logical, out in sorted(step.get("outputs", {}).items()):
        if out.get("in_place"):
            continue
        src = "%s/%s" % (stage, out["rel"])
        dst = "%s/%s" % (step["dir"], out["rel"])
        if out.get("optional"):
            lines.append(
                'if [ -e %s ]; then mv -f %s %s; fi'
                % (_q(src), _q(src), _q(dst))
            )
        else:
            lines.append("mv -f %s %s" % (_q(src), _q(dst)))
    if lines:
        lines.insert(0, "# 提交输出（从临时工作区搬到步骤目录）")
    return lines


def render_system_script(system_rec: dict, workflow_name: str, work_dir: str) -> str:
    """一个体系的完整执行脚本。"""
    name = system_rec["name"]
    lines: List[str] = [
        "#!/usr/bin/env bash",
        "# mdkit plan 生成的执行脚本",
        "# mdkit version: %s" % __version__,
        "#",
        "# 体系:   %s" % name,
        "# 工作流: %s" % workflow_name,
        "# 运行目录: %s" % work_dir,
        "#",
        "# 每个步骤依次做：目录准备 -> mdp 渲染/纯 Python 处理 -> 外部命令 -> 提交输出。",
        "# 该脚本不写 run_status.json、不参与签名与断点续跑；需要这些能力请用 mdkit run。",
        "#",
        "# 用法： bash %s.sh            （确认无误后逐步执行）" % name,
        "",
        "set -euo pipefail",
        "",
        "# 让 python3 能找到 mdkit（脚本所在仓库）",
        'export PYTHONPATH=%s${PYTHONPATH:+:$PYTHONPATH}' % _q(_repo_root()),
        'PY="${PY:-python3}"',
        'RUN_DIR=%s' % _q(work_dir),
        "",
    ]
    for note in system_rec.get("review_notes", []):
        lines.append("# ⚠ %s" % note)
    if system_rec.get("review_notes"):
        lines.append("")

    for step in system_rec["steps"]:
        label = step.get("key") or step["step"]
        if step.get("gate"):
            lines += [
                "# ============================================================",
                "# 暂停点 %s（虚拟门，无命令）" % step["gate"],
                "# 放行: mdkit skip <run_dir> %s %s --reason '...'" % (name, step["gate"]),
                "# ============================================================",
                "",
            ]
            continue

        stage = "%s/%s" % (step["dir"], step.get("stage_name") or ".stage")
        actions = step.get("actions", [])
        lines += [
            "# ============================================================",
            "# 步骤 %s (%s)：%s" % (label, step["step"], step.get("description", "")),
            "# ============================================================",
            'STEP_DIR=%s' % _q(step["dir"]),
        ]
        if not actions and not step.get("outputs"):
            lines += [
                "",
                "# 目录准备",
                'mkdir -p "$STEP_DIR"',
                "",
            ]
            for note in step.get("notes", []):
                lines.append("# %s" % note)
            lines.append("")
            continue
        lines += [
            'STAGE=%s' % _q(stage),
            "",
            "# 目录准备",
            'mkdir -p "$STEP_DIR" "$STAGE"',
            "",
        ]
        for note in step.get("notes", []):
            lines.append("# %s" % note)
        for action in actions:
            if action["kind"] == "py":
                lines.append("# 纯 Python 处理: %s.%s" % (
                    _module_of(action), action["func"]))
                lines.append(_py_call(action))
            else:
                lines += _cmd_lines(action)
        lines.append("")
        commit = _commit_lines(step)
        lines += commit
        if commit:
            lines.append('rm -rf "$STAGE"')
            lines.append("")

    return "\n".join(lines).rstrip("\n") + "\n"


def _repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def write_plan_scripts(result: dict, out_dir: str, log) -> list:
    """把每个体系的脚本写到 ``out_dir/<体系>.sh``，返回写入的路径列表。"""
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for sys_rec in result["systems"]:
        path = os.path.join(out_dir, "%s.sh" % sys_rec["name"])
        text = render_system_script(
            sys_rec, result["workflow"], result["work_dir"]
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)
        written.append(path)
        log.info("已写出执行脚本: %s", path)
    return written
