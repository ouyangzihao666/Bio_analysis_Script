"""Atomic JSON run-status storage with a per-run lock."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import time
from typing import Callable

from mdkit import __version__
from mdkit.exceptions import RunError
from mdkit.io import atomic_write_json


_log = logging.getLogger("mdkit")


STATUS_FILE = "run_status.json"
LOCK_FILE = ".mdkit.lock"


class RunLock:
    """Exclusive lock for a run directory (single runner process)."""

    def __init__(self, run_dir: str):
        self.path = os.path.join(run_dir, LOCK_FILE)
        self._fh = None

    def acquire(self, timeout: float = 0.0) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # 用 a+ 而不是 w：w 会立刻截断文件，而锁文件里存的正是持有者
        # PID。任何一次失败的探测（ctl/watch 都会调用）都会把 PID 抹掉，
        # 导致 _lock_holder_pid 读不到持有者、ctl exec stop 无法定位
        # mdrun 进程。写入放到拿到锁之后，探测方不写、不截断。
        self._fh = open(self.path, "a+")
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fh.seek(0)
                self._fh.truncate(0)
                self._fh.write(str(os.getpid()))
                self._fh.flush()
                return
            except OSError:
                if time.time() >= deadline:
                    try:
                        self._fh.close()
                    except Exception as exc:
                        _log.debug("关闭锁文件失败（忽略）: %s", exc)
                    self._fh = None
                    raise RunError(
                        "run 目录已被其他进程锁定: %s（lock: %s）"
                        % (os.path.dirname(self.path), self.path)
                    )
                time.sleep(0.2)

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


class RunState:
    """Load/save the run_status.json file."""

    def __init__(self, run_dir: str):
        self.run_dir = run_dir
        self.path = os.path.join(run_dir, STATUS_FILE)

    def exists(self) -> bool:
        return os.path.isfile(self.path)

    def load(self) -> dict:
        if not self.exists():
            return {}
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def save(self, data: dict) -> None:
        atomic_write_json(self.path, data, prefix=".status_")

    def update(self, fn: Callable[[dict], None]) -> dict:
        data = self.load()
        fn(data)
        self.save(data)
        return data


def new_step_state() -> dict:
    return {
        "status": "pending",
        "started_at": None,
        "finished_at": None,
        "duration_s": None,
        "exit_code": None,
        "error": None,
        "stderr_tail": None,
        "signature": None,
        "outputs": {},
        "note": None,
        "commands": [],
    }


def init_status(
    run_dir: str,
    run_name: str,
    workflow_path: str,
    systems_path: str,
    systems: list,
    step_ids: list,
    workflow_fingerprint: str = "",
) -> dict:
    """``step_ids`` 为 (步骤键, 步骤名) 列表，键如 08_em。

    同名步骤每次出现都有独立键，状态互不覆盖；步骤名仅用于显示和
    按名称定位。
    """
    data = {
        "run": {
            "name": run_name,
            "workflow": os.path.abspath(workflow_path),
            "systems": os.path.abspath(systems_path),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "work_dir": os.path.abspath(run_dir),
            "workflow_fingerprint": workflow_fingerprint,
            "mdkit_version": __version__,
        },
        "systems": {},
    }
    for system in systems:
        data["systems"][system.name] = {
            "status": "pending",
            "steps": {key: new_step_state() for key, _name in step_ids},
        }
    return data


def load_or_init_status(
    run_dir: str,
    run_name: str,
    workflow_path: str,
    systems_path: str,
    systems: list,
    step_ids: list,
    workflow_fingerprint: str = "",
) -> dict:
    state = RunState(run_dir)
    if not state.exists():
        data = init_status(
            run_dir,
            run_name,
            workflow_path,
            systems_path,
            systems,
            step_ids,
            workflow_fingerprint=workflow_fingerprint,
        )
        state.save(data)
    else:
        data = state.load()
        stored_fingerprint = (data.get("run") or {}).get("workflow_fingerprint")
        current_keys = [key for key, _name in step_ids]
        stored_keys = []
        for entry in (data.get("systems") or {}).values():
            stored_keys = list((entry.get("steps") or {}).keys())
            if stored_keys:
                break
        if stored_fingerprint is None:
            if stored_keys and stored_keys != current_keys:
                data = _backup_and_reset(
                    state,
                    run_dir,
                    run_name,
                    workflow_path,
                    systems_path,
                    systems,
                    step_ids,
                    workflow_fingerprint,
                )
            else:
                data.setdefault("run", {})["workflow_fingerprint"] = (
                    workflow_fingerprint
                )
        elif stored_fingerprint != workflow_fingerprint:
            data = _backup_and_reset(
                state,
                run_dir,
                run_name,
                workflow_path,
                systems_path,
                systems,
                step_ids,
                workflow_fingerprint,
            )
        if not data:
            return state.load()
        current_names = {system.name for system in systems}
        removed = [
            name
            for name in list((data.get("systems") or {}))
            if name not in current_names
        ]
        if removed:
            _backup_status(state)
            for name in removed:
                del data["systems"][name]
        # Merge any missing systems/steps (e.g. config grew)。
        for system in systems:
            sys_entry = data.setdefault(
                "systems", {}
            ).setdefault(
                system.name,
                {"status": "pending", "steps": {}},
            )
            steps = sys_entry.setdefault("steps", {})
            keyset = {key for key, _name in step_ids}
            step_names = {name for _key, name in step_ids}
            # 旧版 run_status 以步骤名为键：迁移到步骤键（如 08_em），
            # 同名第一次出现的键继承旧状态，其余出现得到全新状态。
            for key, name in step_ids:
                if key in steps:
                    continue
                if name in steps and name not in keyset:
                    steps[key] = steps.pop(name)
                else:
                    steps.setdefault(key, new_step_state())
            # 清理迁移后残留的纯名称键（不再属于当前工作流的名称除外）
            for legacy in [k for k in list(steps) if k not in keyset and k in step_names]:
                del steps[legacy]
        state.save(data)
    return data


def _backup_status(state: RunState) -> str:
    if not state.exists():
        return ""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    path = os.path.join(state.run_dir, "run_status.%s.bak.json" % stamp)
    suffix = 1
    while os.path.exists(path):
        path = os.path.join(
            state.run_dir, "run_status.%s-%d.bak.json" % (stamp, suffix)
        )
        suffix += 1
    shutil.copy2(state.path, path)
    return path


def _backup_and_reset(
    state,
    run_dir,
    run_name,
    workflow_path,
    systems_path,
    systems,
    step_ids,
    workflow_fingerprint,
):
    _backup_status(state)
    data = init_status(
        run_dir,
        run_name,
        workflow_path,
        systems_path,
        systems,
        step_ids,
        workflow_fingerprint=workflow_fingerprint,
    )
    state.save(data)
    return data
