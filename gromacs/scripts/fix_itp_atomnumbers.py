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

This wrapper keeps the standalone CLI (with a `.bak` backup per file) while
the core rewrite logic lives in ``mdkit.atomnum``, which ``mdkit ligand_prep``
calls automatically for every ligand itp.

Usage
-----
    python3 fix_itp_atomnumbers.py FILE [FILE ...]
    python3 fix_itp_atomnumbers.py --all DIR      # recursively fix *_GMX.itp
"""

import argparse
import os
import pathlib
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdkit.atomnum import fix_file as _fix_core  # noqa: E402


def fix_file(path):
    """Fix one .itp file (with a .bak backup). Return (changed, skipped)."""
    p = pathlib.Path(path)
    before = p.read_text(encoding="utf-8")
    changed, skipped = _fix_core(path)
    if changed:
        (p.parent / (p.name + ".bak")).write_text(before, encoding="utf-8")
    for lineno, type_name, number in changed:
        print(f"  {p}:{lineno}: {type_name} -> atomic number {number}")
    for lineno, type_name in skipped:
        print(
            f"  WARN: cannot infer element for type '{type_name}' "
            f"({p}:{lineno}); line left unchanged",
            file=sys.stderr,
        )
    if changed:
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
        n, s = fix_file(str(target))
        total_changed += n
        total_skipped += s

    print(f"\nTotal: {total_changed} atomtype line(s) updated, "
          f"{total_skipped} line(s) skipped (unknown element)")
    return 0 if total_skipped == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
