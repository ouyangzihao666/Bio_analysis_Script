"""Transactional step execution: run in a stage dir, commit on success."""

from __future__ import annotations

import os
import shutil
from typing import Dict

from mdkit.exceptions import StepError


class Transaction:
    """Runs a step directly or inside ``<step_dir>/.stage`` in safe mode."""

    def __init__(
        self, step_dir: str, stage_name: str = ".stage", safe: bool = True
    ):
        self.step_dir = os.path.abspath(step_dir)
        self.stage_dir = os.path.join(self.step_dir, stage_name)
        self.safe = bool(safe)

    def begin(self) -> str:
        if not self.safe:
            shutil.rmtree(self.stage_dir, ignore_errors=True)
            os.makedirs(self.step_dir, exist_ok=True)
            return self.step_dir
        if os.path.isdir(self.stage_dir):
            shutil.rmtree(self.stage_dir)
        os.makedirs(self.stage_dir, exist_ok=True)
        return self.stage_dir

    def commit(
        self,
        outputs: Dict[str, str],
        optional: Dict[str, bool],
        in_place=None,
    ) -> Dict[str, str]:
        """Move declared outputs from stage to the step dir.

        ``outputs`` maps logical name -> relative filename (within stage).
        ``optional`` maps logical name -> whether absence is tolerated.
        ``in_place`` names the logical outputs already written into the step
        dir itself (e.g. the rendered mdp): they are verified, not moved.
        Returns dict logical -> final absolute path.
        """
        in_place = in_place or set()
        os.makedirs(self.step_dir, exist_ok=True)
        final = {}
        missing = []
        for logical, rel in outputs.items():
            base = (
                self.step_dir
                if logical in in_place or not self.safe
                else self.stage_dir
            )
            src = os.path.join(base, rel)
            if not os.path.exists(src):
                if optional.get(logical):
                    continue
                missing.append("%s (%s)" % (logical, rel))
                continue
            final[logical] = os.path.join(self.step_dir, rel)
        if missing:
            raise StepError(
                "步骤输出缺失: %s" % ", ".join(missing)
            )
        # 必需输出全部通过校验后才开始搬移（in_place 输出已在步骤目录里，
        # 无需也不应再搬一次）。
        for logical, rel in outputs.items():
            if logical not in final or logical in in_place or not self.safe:
                continue
            src = os.path.join(self.stage_dir, rel)
            dst = os.path.join(self.step_dir, rel)
            if os.path.isdir(src):
                shutil.move(src, dst)
            else:
                os.replace(src, dst)
        shutil.rmtree(self.stage_dir, ignore_errors=True)
        return final

    def abort(self, keep_stage: bool = True) -> None:
        if self.safe and not keep_stage:
            shutil.rmtree(self.stage_dir, ignore_errors=True)


def remove_step_dir(step_dir: str) -> None:
    """Remove a managed step directory (used by ``clean``)."""
    if os.path.isdir(step_dir):
        shutil.rmtree(step_dir)
