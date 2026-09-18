"""Topology include handling tests."""

from __future__ import annotations

import os
import unittest

from mdkit import topology
from mdkit.exceptions import ConfigError

from tests.helpers import TempWorkspace


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def test_local_include_absolutized_remote_kept(self):
        src_dir = os.path.join(self.ws.root, "src")
        os.makedirs(src_dir, exist_ok=True)
        posre = os.path.join(src_dir, "posre.itp")
        with open(posre, "w") as fh:
            fh.write("x")
        src = os.path.join(src_dir, "top.top")
        with open(src, "w") as fh:
            fh.write(
                '#include "posre.itp"\n'
                '#include "amber99sb-ildn.ff/forcefield.itp"\n'
                '#include "/abs/x.itp"\n'
            )
        dst = os.path.join(self.ws.root, "dst.top")
        topology.absolutize_includes(src, dst)
        with open(dst, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn('#include "%s"' % posre, content)
        self.assertIn(
            '#include "amber99sb-ildn.ff/forcefield.itp"', content
        )
        self.assertIn('#include "/abs/x.itp"', content)

    def test_append_molecules_and_rename(self):
        top = self.ws.write(
            "top.top",
            '[ moleculetype ]\n; name  nrexcl\nLIG 3\n\n[ molecules ]\nProtein 1\n',
        )
        topology.append_molecules(top, [("FDME", 1), ("BDO", 2)])
        with open(top, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("FDME", content)
        self.assertIn("BDO", content)
        self.assertRegex(content, r"FDME\s+1")
        self.assertRegex(content, r"BDO\s+2")

    def test_prepare_ligand_itp_strips_duplicate_atomtypes(self):
        itp1 = self.ws.write(
            "a.itp",
            "[ atomtypes ]\nC 12.01 0.0 A 0.0 0.0\n[ moleculetype ]\nA 1\n",
        )
        itp2 = self.ws.write(
            "b.itp",
            "[ atomtypes ]\nC 12.01 0.0 A 0.0 0.0\nN 14.01 0.0 A 0.0 0.0\n"
            "[ moleculetype ]\nB 1\n",
        )
        out1 = self.ws.write("a_out.itp", "")
        out2 = self.ws.write("b_out.itp", "")
        kept = {}
        topology.prepare_ligand_itp(itp1, out1, kept)
        topology.prepare_ligand_itp(itp2, out2, kept)
        with open(out1, encoding="utf-8") as fh:
            c1 = fh.read()
        with open(out2, encoding="utf-8") as fh:
            c2 = fh.read()
        self.assertIn("[ atomtypes ]", c1)
        self.assertNotIn("[ atomtypes ]", c2)
        self.assertIn("[ moleculetype ]", c2)
        self.assertEqual(kept["C"], "C 12.01 0.0 A 0.0 0.0")

    def test_prepare_ligand_itp_rejects_conflicting_types(self):
        itp1 = self.ws.write("a.itp", "[ atomtypes ]\nC 12.01 0.0 A 0.0 0.0\n")
        itp2 = self.ws.write("b.itp", "[ atomtypes ]\nC 99.00 0.0 A 0.0 0.0\n")
        kept = {}
        topology.prepare_ligand_itp(itp1, self.ws.write("a_out.itp", ""), kept)
        with self.assertRaises(ConfigError):
            topology.prepare_ligand_itp(
                itp2, self.ws.write("b_out.itp", ""), kept
            )

    def test_rename_molecule_preserves_leading_indent(self):
        top = self.ws.write(
            "itp.top",
            "[ moleculetype ]\n;name            nrexcl\n FDME             3\n"
            "[ atoms ]\n"
            "; nr type resi res atom cgnr charge mass\n"
            "1 c3 1 MOL C1 1 0.0 12.0\n",
        )
        gro = self.ws.write(
            "lig.gro",
            "lig\n    1\n    1  MOL   O1    1   0.494  -1.555   0.403\n"
            "   2.000   2.000   2.000\n",
        )
        topology.rename_molecule(top, gro, "FDME")
        with open(top, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn(" FDME             3", content)
        self.assertNotIn("FDMEE", content)
        # [ atoms ] 残基名列也应被规范为 gmx_name
        self.assertIn("1  c3  1  FDME  C1", content)
        self.assertNotIn("1  c3  1  MOL", content)
        with open(gro, encoding="utf-8") as fh:
            self.assertIn("    1FDME", fh.read())

    def test_atomnum_fixes_missing_atomic_numbers(self):
        from mdkit import atomnum

        itp = self.ws.write(
            "l.itp",
            "[ atomtypes ]\n"
            " c3  c3  0.00000  0.00000  A  3.39771e-01  4.51035e-01\n"
            " oh  oh  0.00000  0.00000  A  3.24287e-01  3.89112e-01\n"
            "[ moleculetype ]\nMOL 3\n",
        )
        changed, skipped = atomnum.fix_file(itp)
        self.assertEqual(len(changed), 2)
        self.assertEqual(skipped, [])
        with open(itp, encoding="utf-8") as fh:
            content = fh.read()
        import re

        self.assertIsNotNone(re.search(r"^\s*c3\s+c3\s+6\s", content, re.M))
        self.assertIsNotNone(re.search(r"^\s*oh\s+oh\s+8\s", content, re.M))

    def test_merge_ligand_itps_dedupes_atomtypes(self):
        itp1 = self.ws.write(
            "l1.itp",
            "[ atomtypes ]\n;name\n c3  c3  0.0  0.0  A  0.34  0.11\n"
            "[ moleculetype ]\nL1 3\n[ atoms ]\n1 c3 1 L1 C1 1 0.0 12.0\n",
        )
        itp2 = self.ws.write(
            "l2.itp",
            "[ atomtypes ]\n;name\n c3  c3  0.0  0.0  A  0.34  0.11\n"
            " oh  oh  0.0  0.0  A  0.31  0.08\n"
            "[ moleculetype ]\nL2 3\n[ atoms ]\n1 oh 1 L2 O1 1 0.0 16.0\n",
        )
        out = os.path.join(self.ws.root, "merged.itp")
        topology.merge_ligand_itps([itp1, itp2], ["L1", "L2"], out)
        with open(out, encoding="utf-8") as fh:
            content = fh.read()
        self.assertEqual(content.count("[ atomtypes ]"), 1)
        self.assertIn("[ moleculetype ]\nL1 3", content)
        self.assertIn("[ moleculetype ]\nL2 3", content)
        self.assertIn(" oh  oh", content)

    def test_merge_ligand_itps_conflict_raises(self):
        itp1 = self.ws.write(
            "l1.itp",
            "[ atomtypes ]\nc3  c3  0.0  0.0  A  0.34  0.11\n"
            "[ moleculetype ]\nL1 3\n",
        )
        itp2 = self.ws.write(
            "l2.itp",
            "[ atomtypes ]\nc3  c3  9.9  9.9  A  0.99  0.99\n"
            "[ moleculetype ]\nL2 3\n",
        )
        out = os.path.join(self.ws.root, "merged.itp")
        with self.assertRaises(Exception):
            topology.merge_ligand_itps([itp1, itp2], ["L1", "L2"], out)

    def test_count_components_detects_merged_molecules(self):
        merged = self.ws.write(
            "merged.itp",
            "[ moleculetype ]\nMIX 3\n"
            "[ atoms ]\n1 c3 1 MIX C1 1 0.0 12.0\n"
            "2 c3 1 MIX C2 2 0.0 12.0\n"
            "3 oh 1 MIX O1 3 0.0 16.0\n"
            "4 c3 1 MIX C3 4 0.0 12.0\n"
            "5 c3 1 MIX C4 5 0.0 12.0\n"
            "[ bonds ]\n1 2 1\n2 3 1\n4 5 1\n",
        )
        self.assertEqual(topology.count_components(merged), (5, 2))
        single = self.ws.write(
            "single.itp",
            "[ moleculetype ]\nFDME 3\n"
            "[ atoms ]\n1 c3 1 FDME C1 1 0.0 12.0\n"
            "2 c3 1 FDME C2 2 0.0 12.0\n"
            "[ bonds ]\n1 2 1\n",
        )
        self.assertEqual(topology.count_components(single), (2, 1))


if __name__ == "__main__":
    unittest.main()
