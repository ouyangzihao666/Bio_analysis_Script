#!/usr/bin/env python3
"""Add atomic numbers to acpype/GAFF [atomtypes] blocks in GROMACS .itp files.

Background
----------
Since GROMACS 2023 (and in 2026.2), `gmx hbond` identifies donors/acceptors
from the ELEMENT stored in the topology.  That element is derived from the
atomic number column of the [atomtypes] section (t_atom.atomnumber).

acpype writes the old 6-column format

    c3  c3  0.00000  0.00000  A  3.39771e-01  4.51035e-01

i.e. "name bond_type mass charge ptype sigma eps" WITHOUT an atomic number.
grompp therefore stores atomnumber = -1 for every ligand atom, the element
string becomes empty, and `gmx hbond` reports:

    Selection 'Ligand' has 0 acceptors and 0 donors.

This script rewrites each such line to

    c3  c3  6  0.00000  0.00000  A  3.39771e-01  4.51035e-01

(atomic number inserted after the bonded type), which is the format GROMACS
detects as "bonded type + atomic number".  Lines that already contain an
atomic number, or any other line, are left untouched.  A `.bak` copy is saved
next to every modified file.

Usage
-----
    python3 fix_itp_atomnumbers.py FILE [FILE ...]
    python3 fix_itp_atomnumbers.py --all DIR      # recursively fix *_GMX.itp
"""

import argparse
import pathlib
import re
import shutil
import sys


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

SECTION_RE = re.compile(r"^\s*\[\s*atomtypes\s*\]\s*$", re.IGNORECASE)


def atomic_number(atom_type):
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


def is_number(text):
    try:
        float(text)
        return True
    except ValueError:
        return False


def is_int(text):
    try:
        int(text)
        return True
    except ValueError:
        return False


def fix_atomtypes_line(line, fname, lineno, changed, skipped):
    """Rewrite one [atomtypes] line in acpype format; return the new line."""
    stripped = line.strip()
    if not stripped or stripped.startswith(";") or stripped.startswith("#"):
        return line

    head, sep, comment = line.partition(";")
    fields = head.split()
    if len(fields) < 6:
        return line

    type_name, bond_type = fields[0], fields[1]
    # Already has an atomic number column (e.g. CHARMM-style lines).
    if is_int(bond_type):
        return line
    # Not the acpype layout we recognize (mass/charge must be numeric,
    # ptype a single letter).
    if not is_number(fields[2]) or not is_number(fields[3]):
        return line
    if len(fields) < 5 or len(fields[4]) != 1 or not fields[4].isalpha():
        return line

    number = atomic_number(type_name)
    if number is None:
        print(
            f"  WARN: cannot infer element for type '{type_name}' "
            f"({fname}:{lineno}); line left unchanged",
            file=sys.stderr,
        )
        skipped.append((fname, lineno, type_name))
        return line

    new_head = f"{fields[0]:<6} {fields[1]:<6} {number:>2d} " + "  ".join(fields[2:])
    trailing = line[len(line.rstrip("\n")):]
    new_line = new_head + (f" {sep}{comment}".rstrip("\n") if sep else "") + trailing
    changed.append((fname, lineno, type_name, number))
    return new_line


def fix_file(path):
    """Fix one .itp file in place (after writing a .bak). Return counts."""
    p = pathlib.Path(path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = []
    skipped = []
    in_atomtypes = False
    for i, line in enumerate(lines, start=1):
        if SECTION_RE.match(line):
            in_atomtypes = True
            continue
        if re.match(r"^\s*\[\s*\w+\s*\]\s*$", line):
            in_atomtypes = False
        elif in_atomtypes:
            lines[i - 1] = fix_atomtypes_line(line, str(p), i, changed, skipped)

    if not changed:
        print(f"{p}: no changes needed")
        return 0, len(skipped)

    shutil.copy2(p, str(p) + ".bak")
    p.write_text("".join(lines), encoding="utf-8")
    for fname, lineno, type_name, number in changed:
        print(f"  {fname}:{lineno}: {type_name} -> atomic number {number}")
    print(f"{p}: updated {len(changed)} atomtype line(s), backup at {p}.bak")
    return len(changed), len(skipped)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("files", nargs="*", help=".itp files to fix")
    ap.add_argument(
        "--all",
        metavar="DIR",
        help="recursively fix every *_GMX.itp under DIR",
    )
    args = ap.parse_args()

    targets = []
    if args.all:
        root = pathlib.Path(args.all)
        targets = sorted(root.rglob("*_GMX.itp"))
        if not targets:
            print(f"No *_GMX.itp files found under {root}", file=sys.stderr)
            return 1
    targets += [pathlib.Path(f) for f in args.files]

    total_changed = 0
    total_skipped = 0
    for target in targets:
        if not target.is_file():
            print(f"skip (not a file): {target}", file=sys.stderr)
            continue
        n, s = fix_file(target)
        total_changed += n
        total_skipped += s

    print(f"\nTotal: {total_changed} atomtype line(s) updated, "
          f"{total_skipped} line(s) skipped (unknown element)")
    return 0 if total_skipped == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
