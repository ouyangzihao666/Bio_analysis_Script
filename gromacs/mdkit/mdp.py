"""mdp template resolution and YAML-override rendering."""

from __future__ import annotations

import hashlib
import os
import re
from typing import Optional

from mdkit.exceptions import ConfigError


_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")


def _format_value(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_template(spec: str, mdp_dir: str) -> str:
    """Resolve an mdp spec to a template file path.

    ``spec`` may be a builtin name (ions/minim/nvt/npt/md) resolved inside
    ``mdp_dir``, or an explicit ``.mdp`` file path (absolute, or relative to
    the caller's cwd).
    """
    if spec.endswith(".mdp") or "/" in spec or "\\" in spec:
        p = os.path.expanduser(spec)
        if not os.path.isabs(p):
            p = os.path.abspath(p)
        if not os.path.isfile(p):
            raise ConfigError("mdp 文件不存在: %s" % p)
        return p
    p = os.path.join(mdp_dir, spec + ".mdp")
    if not os.path.isfile(p):
        raise ConfigError("内置 mdp 模板不存在: %s（mdp_dir=%s）" % (spec, mdp_dir))
    return p


def render_mdp_text(template_path: str, overrides: Optional[dict]):
    """Render template + overrides; return ``(text, metadata)``.

    ``metadata['overrides']`` reports every requested override that ended up
    in the rendered file, whether it replaced an existing template line or
    was appended. Never modifies the template itself.
    """
    with open(template_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    lines = text.splitlines()
    pending = dict(overrides or {})
    applied = {}
    new_lines = []
    for line in lines:
        m = _KEY_LINE.match(line)
        if m and m.group(1) in pending:
            key = m.group(1)
            value = _format_value(pending.pop(key))
            applied[key] = value
            indent = line[: m.start()]
            new_lines.append("%s%s = %s" % (indent, key, value))
        else:
            new_lines.append(line)
    for key, value in pending.items():
        rendered_value = _format_value(value)
        applied[key] = rendered_value
        new_lines.append("%s = %s" % (key, rendered_value))
    rendered = "\n".join(new_lines) + "\n"
    info = {
        "template": os.path.abspath(template_path),
        "template_sha256": sha256_text(text),
        "overrides": applied,
    }
    return rendered, info


def mdp_metadata(template_path: str, overrides: Optional[dict]) -> dict:
    """Metadata of the rendered mdp without writing anything (plan/dry-run)."""
    return render_mdp_text(template_path, overrides)[1]


def render_mdp(template_path: str, overrides: Optional[dict], out_path: str) -> dict:
    """Render a template plus overrides into ``out_path``.

    Returns metadata dict: {template, template_sha256, overrides}.
    """
    rendered, info = render_mdp_text(template_path, overrides)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(rendered)
    return info
