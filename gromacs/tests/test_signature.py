"""Step signature / output provenance records."""

from __future__ import annotations

import os
import tempfile
import unittest

from mdkit.signature import (
    OUTPUT_HASH_MAX_BYTES,
    output_record,
    step_signature,
)


class StepSignatureTests(unittest.TestCase):
    def _sig(self, params):
        return step_signature("em", "1.2", params, {"ions_gro": "abc"})

    def test_on_failure_excluded_from_signature(self):
        """失败处置策略不影响计算结果，不应让已完成步骤重算。"""
        base = {"mdp": "minim", "maxwarn": 5, "on_failure": "auto"}
        paused = dict(base, on_failure="pause")
        self.assertEqual(self._sig(base), self._sig(paused))

    def test_other_params_still_change_signature(self):
        base = {"mdp": "minim", "maxwarn": 5, "on_failure": "auto"}
        changed = dict(base, maxwarn=1)
        self.assertNotEqual(self._sig(base), self._sig(changed))

    def test_inputs_still_change_signature(self):
        self.assertNotEqual(
            step_signature("em", "1.2", {"mdp": "minim"}, {"ions_gro": "a"}),
            step_signature("em", "1.2", {"mdp": "minim"}, {"ions_gro": "b"}),
        )


class OutputRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_small_file_records_sha256_and_size(self):
        path = os.path.join(self.tmp.name, "small.gro")
        with open(path, "w") as fh:
            fh.write("x" * 100)
        rec = output_record(path)
        self.assertEqual(rec["size"], 100)
        self.assertIsNotNone(rec["sha256"])
        self.assertIsNotNone(rec["mtime"])

    def test_large_file_skips_sha256(self):
        """上百 GB 的轨迹不再逐次哈希：超阈值只记 size/mtime。"""
        path = os.path.join(self.tmp.name, "big.xtc")
        with open(path, "wb") as fh:
            fh.truncate(OUTPUT_HASH_MAX_BYTES + 1)
        rec = output_record(path)
        self.assertIsNone(rec["sha256"])
        self.assertEqual(rec["size"], OUTPUT_HASH_MAX_BYTES + 1)
        self.assertIsNotNone(rec["mtime"])

    def test_directory_marked_dir(self):
        path = os.path.join(self.tmp.name, "sub")
        os.makedirs(path)
        self.assertTrue(output_record(path)["dir"])


if __name__ == "__main__":
    unittest.main()
