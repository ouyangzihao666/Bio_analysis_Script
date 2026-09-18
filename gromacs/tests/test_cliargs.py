"""Option-level merging tests."""

from __future__ import annotations

import unittest

from mdkit.cliargs import merge_cli_options, parse_options, slot_missing_ntmpi


class CliArgsTests(unittest.TestCase):
    def test_parse_options(self):
        self.assertEqual(
            parse_options(["-deffnm", "x", "-v", "-ntomp", "32"]),
            [("-deffnm", "x"), ("-v", None), ("-ntomp", "32")],
        )

    def test_merge_dedups_last_wins(self):
        merged = merge_cli_options(
            ["mdrun", "-deffnm", "md", "-gpu_id", "0", "-v"],
            ["-gpu_id", "1", "-pinoffset", "64"],
        )
        self.assertEqual(
            merged,
            ["mdrun", "-deffnm", "md", "-gpu_id", "1", "-v", "-pinoffset", "64"],
        )
        self.assertEqual(merged.count("-gpu_id"), 1)

    def test_merge_flag_dedup(self):
        merged = merge_cli_options(["-v"], ["-v"])
        self.assertEqual(merged, ["-v"])

    def test_merge_three_layers(self):
        merged = merge_cli_options(
            ["-ntomp", "8"],
            ["-ntmpi", "1", "-ntomp", "16"],
            ["-ntomp", "32", "-gpu_id", "0"],
        )
        self.assertEqual(
            merged,
            ["-ntomp", "32", "-ntmpi", "1", "-gpu_id", "0"],
        )

    def test_negative_number_is_a_value(self):
        """-nt -1 / -maxwarn -1 的负数是值，不是新选项。"""
        self.assertEqual(parse_options(["-nt", "-1"]), [("-nt", "-1")])
        self.assertEqual(parse_options(["-maxwarn", "-1"]), [("-maxwarn", "-1")])
        self.assertEqual(
            parse_options(["-nt", "-1", "-v"]), [("-nt", "-1"), ("-v", None)]
        )

    def test_merge_negative_number_last_wins(self):
        """覆盖负数值选项时不得留下游离的负数（会被 gmx 当位置参数）。"""
        self.assertEqual(merge_cli_options(["-nt", "-1"], ["-nt", "4"]), ["-nt", "4"])
        self.assertEqual(
            merge_cli_options(["-maxwarn", "5"], ["-maxwarn", "-1"]),
            ["-maxwarn", "-1"],
        )
        self.assertEqual(
            merge_cli_options(
                ["-ntmpi", "1", "-ntomp", "32", "-gpu_id", "0"], ["-nt", "-1"]
            ),
            ["-ntmpi", "1", "-ntomp", "32", "-gpu_id", "0", "-nt", "-1"],
        )

    def test_slot_gpu_ntomp_requires_ntmpi(self):
        self.assertIsNone(slot_missing_ntmpi(""))
        self.assertIsNone(slot_missing_ntmpi("-ntomp 32"))
        self.assertIsNone(slot_missing_ntmpi("-ntmpi 1 -ntomp 32 -gpu_id 1"))
        self.assertIsNone(slot_missing_ntmpi("-ntomp 16 -nb cpu"))
        self.assertIsNotNone(slot_missing_ntmpi("-ntomp 32 -gpu_id 0"))
        problem = slot_missing_ntmpi("-ntomp 32 -gpu_id 1 -pinoffset 64")
        self.assertIsNotNone(problem)
        self.assertIn("-ntmpi", problem)
        problem2 = slot_missing_ntmpi("-ntomp 16 -nb gpu")
        self.assertIsNotNone(problem2)


if __name__ == "__main__":
    unittest.main()
