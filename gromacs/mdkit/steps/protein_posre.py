"""Protein position restraints with multiple force-constant levels.

pdb2gmx normally writes one posre.itp and includes it under ``#ifdef POSRES``.
This step rewrites that include into separate ``POSRES_PROT_*`` blocks so EM
and heating can use 50 and 10 kcal/mol/A^2 without regenerating the protein.
"""

from __future__ import annotations

import os
import re

from mdkit import topology
from mdkit.exceptions import ConfigError, StepError
from mdkit.steps.base import Step


_DEFINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_POSRE_ATOM_RE = re.compile(
    r"^\s*(\d+)\s+(\d+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s*$"
)
_PREPROC_OPEN_RE = re.compile(r"^\s*#\s*(if|ifdef|ifndef)\b")
_PREPROC_CLOSE_RE = re.compile(r"^\s*#\s*endif\b")
_INCLUDE_RE = re.compile(r'^\s*#\s*include\s+"([^"]+)"\s*$')
_PROT_DEFINE_RE = re.compile(r"^\s*#\s*ifdef\s+POSRES_PROT_\w+\s*$")


def validate_levels(levels: dict) -> dict:
    """Validate and normalize a ``{define: force_constant}`` mapping."""
    normalized = {}
    used_fc = set()
    for define, value in (levels or {}).items():
        if not _DEFINE_RE.match(define):
            raise ConfigError("protein_posre: invalid macro name %r" % define)
        try:
            fc = float(value)
        except (TypeError, ValueError):
            raise ConfigError(
                "protein_posre: invalid force constant %r for %s" % (value, define)
            )
        if fc <= 0:
            raise ConfigError(
                "protein_posre: force constant must be positive for %s" % define
            )
        tag = "%g" % fc
        if tag in used_fc:
            raise ConfigError(
                "protein_posre: duplicate force constant %s" % tag
            )
        used_fc.add(tag)
        normalized[define] = fc
    return normalized


def _find_posres_blocks(lines):
    blocks = []
    index = 0
    while index < len(lines):
        if lines[index].strip() != "#ifdef POSRES":
            index += 1
            continue
        depth = 1
        end = index + 1
        while end < len(lines) and depth:
            if _PREPROC_OPEN_RE.match(lines[end]):
                depth += 1
            elif _PREPROC_CLOSE_RE.match(lines[end]):
                depth -= 1
            end += 1
        if depth:
            raise StepError(
                "protein_posre: unclosed #ifdef POSRES block at line %d"
                % (index + 1)
            )
        blocks.append((index, end - 1))
        index = end
    return blocks


def _find_include(lines, start, end):
    for line in lines[start : end + 1]:
        match = _INCLUDE_RE.match(line)
        if match:
            return match.group(1)
    return None


def _rewrite_fc(source, destination, force_constant):
    with open(source, "r", encoding="utf-8", errors="replace") as handle:
        lines = handle.read().splitlines()
    output = []
    rewritten = 0
    for line in lines:
        match = _POSRE_ATOM_RE.match(line)
        if not match:
            output.append(line)
            continue
        atom_index = int(match.group(1))
        function_type = match.group(2)
        output.append(
            "%d %s %g %g %g"
            % (
                atom_index,
                function_type,
                force_constant,
                force_constant,
                force_constant,
            )
        )
        rewritten += 1
    if not rewritten:
        raise StepError(
            "protein_posre: no position_restraints atom lines in %s" % source
        )
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    with open(destination, "w", encoding="utf-8") as handle:
        handle.write("\n".join(output) + "\n")


def apply_posre_topology(source_top, destination_top, stage_dir, step_dir, levels):
    """Create a protein topology with ``POSRES_PROT_*`` restraint switches."""
    topology.absolutize_includes(source_top, destination_top)
    levels = validate_levels(levels)
    if not levels:
        return

    with open(destination_top, "r", encoding="utf-8", errors="replace") as handle:
        lines = handle.read().splitlines()

    blocks = _find_posres_blocks(lines)
    if not blocks:
        if any(_PROT_DEFINE_RE.match(line) for line in lines):
            return
        raise StepError(
            "protein_posre: no #ifdef POSRES block found in %s" % destination_top
        )

    source_dir = os.path.dirname(os.path.abspath(source_top))
    restraint_cache = {}
    replacements = []

    for start, end in blocks:
        include = _find_include(lines, start, end)
        if include is None:
            raise StepError(
                "protein_posre: no quoted include in POSRES block at line %d"
                % (start + 1)
            )
        source_posre = (
            include
            if os.path.isabs(include)
            else os.path.normpath(os.path.join(source_dir, include))
        )
        if not os.path.isfile(source_posre):
            raise StepError(
                "protein_posre: restraint file not found: %s" % source_posre
            )

        base = os.path.splitext(os.path.basename(source_posre))[0]
        base = base[len("posre_") :] if base.startswith("posre_") else base
        label = base if base != "posre" else "protein"

        new_block = []
        for define, force_constant in levels.items():
            tag = "%g" % force_constant
            key = (source_posre, tag)
            if key not in restraint_cache:
                filename = "posre_%s_%s.itp" % (label, tag)
                _rewrite_fc(
                    source_posre,
                    os.path.join(stage_dir, filename),
                    force_constant,
                )
                restraint_cache[key] = os.path.join(step_dir, filename)
            new_block.extend(
                [
                    "",
                    "#ifdef %s" % define,
                    '#include "%s"' % restraint_cache[key],
                    "#endif",
                ]
            )
        replacements.append((start, end, new_block))

    output = []
    cursor = 0
    for start, end, replacement in sorted(replacements):
        output.extend(lines[cursor:start])
        output.extend(replacement)
        cursor = end + 1
    output.extend(lines[cursor:])

    with open(destination_top, "w", encoding="utf-8") as handle:
        handle.write("\n".join(output) + "\n")


class ProteinPosreStep(Step):
    name = "protein_posre"
    version = "26.1120.1"
    description = "Rewrite protein position restraints into multiple POSRES_PROT_* levels"
    inputs = []
    outputs = []
    param_schema = {
        "posre_levels": {"type": dict, "default": {}},
    }
    env_requirements = []

    def resolve_inputs(self, system, registry=None):
        return ["complex_top"] if system.has_ligands else ["topol_top"]

    def actions(self, ctx):
        levels = validate_levels(ctx.params.get("posre_levels") or {})
        top_logical = "complex_top" if ctx.system.has_ligands else "topol_top"
        source_top = ctx.get_input(top_logical)
        filename = (
            "%s_complex.top" % ctx.system.name
            if ctx.system.has_ligands
            else "%s_topol.top" % ctx.system.name
        )
        destination_top = ctx.register_output("posre_top", filename)

        for force_constant in levels.values():
            tag = "%g" % force_constant
            ctx.register_output(
                "protein_posre_%s" % tag,
                "posre_protein_%s.itp" % tag,
                optional=True,
            )

        return [
            (
                "py",
                apply_posre_topology,
                (source_top, destination_top, ctx.cwd, ctx.step_dir, levels),
                {},
            )
        ]

    def run(self, ctx):
        self.execute(ctx)
