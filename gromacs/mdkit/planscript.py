"""Render a human-readable executable script from ``mdkit plan``."""

from __future__ import annotations

import json
import os
import shlex
from typing import List, Optional

from mdkit import __version__


def _q(value) -> str:
    return shlex.quote(str(value))


def _dq(value) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )


def _path_ref(value: str, mappings: dict) -> Optional[str]:
    path = os.path.abspath(str(value))
    for variable, root in sorted(
        mappings.items(), key=lambda item: len(item[1]), reverse=True
    ):
        root = os.path.abspath(root)
        if path == root:
            return "${%s}" % variable
        prefix = root + os.sep
        if path.startswith(prefix):
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            return "${%s}/%s" % (variable, relative)
    return None


def _shell_token(token: str, mappings: dict) -> str:
    ref = _path_ref(token, mappings)
    if ref:
        escaped = ref.replace("\\", "\\\\").replace('"', '\\"')
        return '"%s"' % escaped
    return _q(token)


def _argv(argv: List[str], mappings: dict) -> str:
    return " ".join(_shell_token(str(token), mappings) for token in argv)


def _json_value(value, mappings: dict):
    if isinstance(value, str):
        return _path_ref(value, mappings) or value
    if isinstance(value, list):
        return [_json_value(item, mappings) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item, mappings) for key, item in value.items()}
    return value


def _module_of(action: dict) -> str:
    return action.get("module") or action.get("module_file") or ""


def _py_call(action: dict, mappings: dict) -> str:
    args = json.dumps(
        _json_value(action["args"], mappings), ensure_ascii=False
    )
    line = '"$PY" -m mdkit.call %s %s --args %s --expand-env' % (
        _q(_module_of(action)),
        _q(action["func"]),
        _q(args),
    )
    if action.get("kwargs"):
        kwargs = json.dumps(
            _json_value(action["kwargs"], mappings), ensure_ascii=False
        )
        line += " --kwargs %s" % _q(kwargs)
    return line


def _mdrun_tee(argv: List[str], cwd: str) -> Optional[str]:
    if argv and argv[0] == "mdrun" and "-deffnm" in argv:
        deffnm = argv[argv.index("-deffnm") + 1]
        return os.path.join(cwd, deffnm + ".mdrun.out")
    return None


def _cmd_lines(action: dict, mappings: dict) -> List[str]:
    argv = action["argv"]
    prefix = "gmx " if action["kind"] == "gmx" else ""
    command = prefix + _argv(argv, mappings)
    if action["kind"] == "gmx" and argv and argv[0] == "mdrun":
        command += " ${SLOT_ARGS}"
    if action.get("stdin"):
        command = "printf '%%b' %s | %s" % (_q(action["stdin"]), command)
    tee = _mdrun_tee(argv, action["cwd"]) if action["kind"] == "gmx" else None
    if tee:
        command = "%s 2>&1 | tee %s" % (
            command,
            _shell_token(tee, mappings),
        )
    return ['( cd %s && %s )' % (_shell_token(action["cwd"], mappings), command)]


def _relative_ref(root_var: str, relative: str) -> str:
    relative = str(relative).replace("\\", "/")
    escaped = relative.replace('"', '\\"')
    return '"${%s}/%s"' % (root_var, escaped)


def _commit_lines(step: dict) -> List[str]:
    lines = []
    for _logical, out in sorted(step.get("outputs", {}).items()):
        if out.get("in_place"):
            continue
        src = _relative_ref("STAGE", out["rel"])
        dst = _relative_ref("STEP_DIR", out["rel"])
        if out.get("optional"):
            lines.append("if [ -e %s ]; then mv -f %s %s; fi" % (src, src, dst))
        else:
            lines.append("mv -f %s %s" % (src, dst))
    if not lines:
        return []
    return [
        'if [ "$SAFE" = "1" ]; then',
        "  # 提交输出（从 .stage 搬到步骤目录）",
    ] + ["  " + line for line in lines] + [
        '  rm -rf -- "$STAGE"',
        "fi",
    ]


def render_system_script(
    system_rec: dict,
    workflow_name: str,
    work_dir: str,
    safe: bool = False,
) -> str:
    name = system_rec["name"]
    system_dir = os.path.join(work_dir, name)
    slot = system_rec.get("system_slot")
    slot_value = "" if slot is None else str(slot)
    lines: List[str] = [
        "#!/usr/bin/env bash",
        "# mdkit plan 生成的执行脚本",
        "# mdkit version: %s" % __version__,
        "#",
        "# 工作流: %s" % workflow_name,
        "",
        "set -euo pipefail",
        "",
        "# 可按需要覆盖这些变量。",
        'WORK_DIR="${WORK_DIR:-%s}"' % _dq(work_dir),
        'SYSTEM="${SYSTEM:-%s}"' % _dq(name),
        'SYSTEM_DIR="$WORK_DIR/$SYSTEM"',
        'SYSTEM_SLOT="${SYSTEM_SLOT:-%s}"' % _dq(slot_value),
        'SLOT_ARGS="${SLOT_ARGS:-%s}"' % _dq(system_rec.get("slot_args", "")),
        'SAFE="${SAFE:-%d}"' % (1 if safe else 0),
        "export WORK_DIR SYSTEM SYSTEM_DIR SYSTEM_SLOT SLOT_ARGS SAFE",
        'export PYTHONPATH=%s${PYTHONPATH:+:$PYTHONPATH}' % _q(_repo_root()),
        'PY="${PY:-python3}"',
        "",
        "_gate() {",
        '  local label="$1"',
        '  local message="$2"',
        '  printf "\\n[虚拟门] %s: %s\\n" "$label" "$message"',
        '  if [ "${MDKIT_AUTO_RELEASE:-0}" != "1" ]; then',
        '    read -r -p "按 Enter 继续..." _ || {',
        '      printf "\\n虚拟门等待被中断\\n" >&2',
        "      return 130",
        "    }",
        "  fi",
        "}",
        "",
    ]
    for note in system_rec.get("review_notes", []):
        lines.append("# ⚠ %s" % note)
    if system_rec.get("review_notes"):
        lines.append("")

    for step in system_rec["steps"]:
        label = step.get("key") or step["step"]
        if step.get("gate"):
            message = (step.get("params") or {}).get("message", "")
            lines += [
                "# ============================================================",
                "# 暂停门 %s" % step["gate"],
                "# ============================================================",
                "_gate %s %s" % (_q(step["gate"]), _q(message)),
                "",
            ]
            continue

        actions = step.get("actions", [])
        step_rel = os.path.relpath(step["dir"], system_dir).replace(os.sep, "/")
        lines += [
            "# ============================================================",
            "# 步骤 %s (%s)：%s"
            % (label, step["step"], step.get("description", "")),
            "# ============================================================",
            'STEP_DIR="$SYSTEM_DIR"/%s' % _q(step_rel),
            'if [ "$SAFE" = "1" ]; then',
            '  STAGE="$STEP_DIR/.stage"',
            '  mkdir -p "$STEP_DIR" "$STAGE"',
            "else",
            '  STAGE="$STEP_DIR"',
            '  mkdir -p "$STEP_DIR"',
            "fi",
            "export STEP_DIR STAGE",
            "",
        ]
        for note in step.get("notes", []):
            lines.append("# %s" % note)
        mappings = {
            "STEP_DIR": step["dir"],
            "STAGE": (
                os.path.join(step["dir"], step.get("stage_name") or ".stage")
                if step.get("safe", safe)
                else step["dir"]
            ),
            "SYSTEM_DIR": system_dir,
            "WORK_DIR": work_dir,
        }
        for action in actions:
            if action["kind"] == "py":
                lines.append(
                    "# 纯 Python 处理: %s.%s"
                    % (_module_of(action), action["func"])
                )
                lines.append(_py_call(action, mappings))
            else:
                lines.extend(_cmd_lines(action, mappings))
        lines.append("")
        commit = _commit_lines(step)
        if commit:
            lines.extend(commit)
            lines.append("")

    return "\n".join(lines).rstrip("\n") + "\n"


def _repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def write_plan_scripts(result: dict, out_dir: str, log) -> list:
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for sys_rec in result["systems"]:
        path = os.path.join(out_dir, "%s.sh" % sys_rec["name"])
        text = render_system_script(
            sys_rec,
            result["workflow"],
            result["work_dir"],
            safe=bool(result.get("safe", False)),
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)
        written.append(path)
        log.info("已写出执行脚本: %s", path)
    return written
