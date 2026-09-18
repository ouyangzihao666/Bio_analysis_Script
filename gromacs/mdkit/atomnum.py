"""Add atomic numbers to acpype/GAFF [atomtypes] blocks in GROMACS .itp files.

Since GROMACS 2023 (and in 2026.2), ``gmx hbond`` identifies donors and
acceptors from the ELEMENT stored in the topology, which is derived from the
atomic number column of the ``[ atomtypes ]`` section (t_atom.atomnumber).
acpype writes the old 6-column format without that column, so ligand atoms
get atomnumber = -1, the element string is empty, and ``gmx hbond`` reports
0 acceptors / 0 donors. This module rewrites such lines, inserting the
atomic number after the bonded type.

The standalone CLI wrapper (``scripts/fix_itp_atomnumbers.py``) adds
``.bak`` backups; the in-pipeline caller (``ligand_prep``) uses
:func:`fix_file` directly.
"""

from __future__ import annotations

import pathlib
import re
from typing import List, Optional, Tuple

SECTION_RE = re.compile(r"^\s*\[\s*atomtypes\s*\]\s*$", re.IGNORECASE)
_OTHER_SECTION_RE = re.compile(r"^\s*\[\s*\w+\s*\]\s*$")

# GAFF/GAFF2 organic atom types are lowercase.  Multi-character exceptions
# must be tested before the single-letter fallback (e.g. "cl" is chlorine,
# "br" is bromine; "ca" is aromatic CARBON, not calcium).
LOWERCASE_EXCEPTIONS = {
    "cl": 17, "br": 35, "al": 13, "si": 14, "ga": 31, "ge": 32,
    "as": 33, "se": 34, "te": 52, "sn": 50, "sb": 51, "bi": 83,
    "be": 4, "b": 5, "i": 53,
}
LOWERCASE_FIRST_LETTER = {
    "h": 1, "c": 6, "n": 7, "o": 8, "f": 9, "p": 15, "s": 16, "d": 1,
}

# Capitalized names in acpype ITPs are ions/metals (Na, Cl, Ca2+, Zn, ...).
# The key is the element symbol lowercased, with charge digits stripped.
ION_ELEMENTS = {
    "h": 1, "li": 3, "be": 4, "b": 5, "c": 6, "n": 7, "o": 8, "f": 9,
    "na": 11, "mg": 12, "al": 13, "si": 14, "p": 15, "s": 16, "cl": 17,
    "k": 19, "ca": 20, "sc": 21, "ti": 22, "v": 23, "cr": 24, "mn": 25,
    "fe": 26, "co": 27, "ni": 28, "cu": 29, "zn": 30, "ga": 31, "ge": 32,
    "as": 33, "se": 34, "br": 35, "rb": 37, "sr": 38, "y": 39, "zr": 40,
    "nb": 41, "mo": 42, "tc": 43, "ru": 44, "rh": 45, "pd": 46, "ag": 47,
    "cd": 48, "in": 49, "sn": 50, "sb": 51, "te": 52, "i": 53,
    "cs": 55, "ba": 56, "la": 57, "ce": 58, "pr": 59, "nd": 60,
    "sm": 62, "eu": 63, "gd": 64, "tb": 65, "dy": 66, "ho": 67,
    "er": 68, "tm": 69, "yb": 70, "lu": 71, "hf": 72, "ta": 73,
    "w": 74, "re": 75, "os": 76, "ir": 77, "pt": 78, "au": 79,
    "hg": 80, "tl": 81, "pb": 82, "bi": 83, "po": 84, "at": 85,
    "rn": 86, "fr": 87, "ra": 88, "ac": 89, "th": 90, "pa": 91,
    "u": 92, "np": 93, "pu": 94, "am": 95, "cm": 96, "bk": 97,
    "cf": 98, "es": 99, "fm": 100, "md": 101, "no": 102, "lr": 103,
}


def atomic_number(atom_type: str) -> Optional[int]:
    """Return the atomic number for a GAFF-style atom type name, or None."""
    t = atom_type.strip()
    if t.lower() == "du":  # dummy atom
        return None
    if t.islower():
        if t in LOWERCASE_EXCEPTIONS:
            return LOWERCASE_EXCEPTIONS[t]
        return LOWERCASE_FIRST_LETTER.get(t[0]) if t else None
    # Contains an uppercase letter: treat as an ion/element name, e.g. "Na",
    # "Cl-", "Ca2+", "Zn".  Strip everything except letters and match case-
    # insensitively against the periodic table.
    key = "".join(ch for ch in t if ch.isalpha()).lower()
    return ION_ELEMENTS.get(key)


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _is_int(text: str) -> bool:
    try:
        int(text)
        return True
    except ValueError:
        return False


def fix_atomtypes_line(line: str) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    """Rewrite one [atomtypes] line in acpype format.

    Returns ``(new_line, type_name, atomic_number)``. ``new_line`` is None
    when the line needs no change; ``type_name`` is set (with atomic_number
    None) when the element cannot be inferred.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith(";") or stripped.startswith("#"):
        return None, None, None

    head, sep, comment = line.partition(";")
    fields = head.split()
    if len(fields) < 6:
        return None, None, None

    type_name, bond_type = fields[0], fields[1]
    # Already has an atomic number column (e.g. CHARMM-style lines).
    if _is_int(bond_type):
        return None, None, None
    # Not the acpype layout we recognize (mass/charge must be numeric,
    # ptype a single letter).
    if not _is_number(fields[2]) or not _is_number(fields[3]):
        return None, None, None
    if len(fields) < 5 or len(fields[4]) != 1 or not fields[4].isalpha():
        return None, None, None

    number = atomic_number(type_name)
    if number is None:
        return None, type_name, None

    new_head = f"{fields[0]:<6} {fields[1]:<6} {number:>2d} " + "  ".join(fields[2:])
    trailing = line[len(line.rstrip("\n")):]
    new_line = new_head + (f" {sep}{comment}".rstrip("\n") if sep else "") + trailing
    return new_line, type_name, number


def fix_file(path: str) -> Tuple[List[tuple], List[tuple]]:
    """Rewrite atomtype lines missing an atomic number, in place.

    Returns ``(changed, skipped)`` where each element is
    ``(lineno, type_name[, atomic_number])``. No ``.bak`` is written; the
    CLI wrapper adds one.
    """
    p = pathlib.Path(path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    changed: List[tuple] = []
    skipped: List[tuple] = []
    in_atomtypes = False
    for i, line in enumerate(lines, start=1):
        if SECTION_RE.match(line):
            in_atomtypes = True
            continue
        if _OTHER_SECTION_RE.match(line):
            in_atomtypes = False
        elif in_atomtypes:
            new_line, type_name, number = fix_atomtypes_line(line)
            if new_line is not None:
                lines[i - 1] = new_line
                changed.append((i, type_name, number))
            elif type_name is not None:
                skipped.append((i, type_name))
    if changed:
        p.write_text("".join(lines), encoding="utf-8")
    return changed, skipped
