"""mdkit ctl: unified status / queue / execution / intervention control."""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import subprocess
import sys
import time
from typing import List, Optional

from mdkit import __version__
from mdkit.batch import MDKIT_SCRIPT, validate_slots
from mdkit.config import load_systems, load_workflow
from mdkit.exceptions import ConfigError
from mdkit.io import emit
from mdkit.monitor import RunState
from mdkit.progress import step_progress
from mdkit.queue import Queue, new_item, run_locked
from mdkit.runner import (
    cmd_clean,
    cmd_retry,
    cmd_rollback,
    cmd_skip,
)


_log = logging.getLogger("mdkit")


def _load_queue(args) -> Queue:
    q = Queue(args.queue)
    if not q.exists():
        raise ConfigError("队列不存在: %s（先用 mdkit ctl init 创建）" % args.queue)
    return q


def _system_names(systems_cfg, names: Optional[List[str]]) -> List[str]:
    if not names:
        return [s.name for s in systems_cfg.systems]
    for n in names:
        if systems_cfg.system_by_name(n) is None:
            raise ConfigError("体系不存在: %s" % n)
    return list(names)


# ----------------------------------------------------------------------
# ctl init
# ----------------------------------------------------------------------
def ctl_init(args, log) -> int:
    workflow = load_workflow(args.workflow)
    systems_cfg = load_systems(args.systems)
    work_dir_base = os.path.abspath(args.work_dir_base)
    queue_path = os.path.join(work_dir_base, "queue.json")
    if os.path.isfile(queue_path):
        raise ConfigError("队列已存在: %s（如需重建请删除或用 ctl queue sync）" % queue_path)
    slots = [dict(s) for s in systems_cfg.slots]
    next_index = max((s["index"] for s in slots), default=-1) + 1
    for arg in args.slot or []:
        slots.append({"index": next_index, "args": str(arg)})
        next_index += 1
    validate_slots(slots)
    if args.concurrency is not None:
        if not (
            isinstance(args.concurrency, int)
            and not isinstance(args.concurrency, bool)
            and args.concurrency >= 1
        ):
            raise ConfigError("--concurrency 必须是不小于 1 的整数")
        concurrency = args.concurrency
    else:
        concurrency = systems_cfg.concurrency
    items = {}
    for name in _system_names(systems_cfg, args.system):
        system = systems_cfg.system_by_name(name)
        items[name] = new_item(name, system.slot, os.path.join(work_dir_base, name))
    data = {
        "queue": {
            "mdkit_version": __version__,
            "workflow": os.path.abspath(workflow.path),
            "systems": os.path.abspath(systems_cfg.path),
            "work_dir_base": work_dir_base,
            "slots": slots,
            "concurrency": concurrency,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "stop_requested": False,
            "watch_pid": None,
        },
        "items": items,
    }
    q = Queue(queue_path)
    q.save(data)
    result = {
        "queue": queue_path,
        "systems": list(items),
        "slots": slots,
        "concurrency": concurrency,
    }
    emit(result, args.json)
    if not args.json and log:
        log.info("队列已创建: %s（%d 个体系，并发 %d）", queue_path, len(items), concurrency)
    return 0


# ----------------------------------------------------------------------
# ctl status
# ----------------------------------------------------------------------
def ctl_status(args, log) -> int:
    q = _load_queue(args)
    data = q.load()
    workflow = None
    try:
        workflow = load_workflow(data["queue"]["workflow"])
    except Exception:
        workflow = None
    template_loads = {}
    for s in data["queue"]["slots"]:
        template_loads[s["index"]] = 0
    for it in data["items"].values():
        if it["status"] == "running" and it.get("template") is not None:
            template_loads[it["template"]] = template_loads.get(it["template"], 0) + 1
    out = {
        "queue": data["queue"]["workflow"],
        "work_dir_base": data["queue"]["work_dir_base"],
        "concurrency": data["queue"]["concurrency"],
        "slots": data["queue"]["slots"],
        "template_loads": template_loads,
        "stop_requested": bool(data["queue"].get("stop_requested")),
        "watch_pid": data["queue"].get("watch_pid"),
        "items": {},
    }
    for name, item in data["items"].items():
        rec = dict(item)
        rs_path = os.path.join(item["run_dir"], "run_status.json")
        if os.path.isfile(rs_path):
            try:
                rs = RunState(item["run_dir"]).load()
                entry = (rs.get("systems") or {}).get(name, {})
                rec["run_status"] = entry.get("status")
                rec["step_status"] = {
                    k: v.get("status") for k, v in (entry.get("steps") or {}).items()
                }
                rec["choices"] = {
                    k: v.get("choice")
                    for k, v in (entry.get("steps") or {}).items()
                    if v.get("choice")
                }
                if workflow:
                    gates = entry.get("gates") or {}
                    rec["gates"] = {
                        g.gate_ref: gates.get(g.gate_ref, "pending")
                        for g in workflow.virtual_gates()
                    }
            except Exception as exc:
                _log.debug("读取 run_status 补充队列状态失败（忽略）: %s", exc)
        rec["next_action"] = _next_action(rec)
        out["items"][name] = rec
    if args.json:
        emit(out, True)
        return 0
    print("队列: %s（并发 %d/%d，stop=%s）" % (
        out["queue"],
        sum(template_loads.values()),
        out["concurrency"],
        out["stop_requested"],
    ))
    print("模板占用: %s" % template_loads)
    for name, item in data["items"].items():
        rec = out["items"][name]
        print("[%s] %s%s" % (
            name,
            rec["status"],
            ("  模板 %s" % rec["template"]) if rec["status"] == "running" and rec.get("template") is not None else "",
        ))
        if rec.get("note"):
            print("    note: %s" % rec["note"])
        if rec.get("run_status") and rec["status"] == "running":
            step_status = rec.get("step_status") or {}
            running_step = [k for k, v in step_status.items() if v == "running"]
            if running_step and workflow:
                p = step_progress(workflow, item["run_dir"], name, running_step[0])
                if p:
                    print("    %s: step %s, t=%.1f ps%s" % (
                        running_step[0],
                        p.get("step"),
                        p.get("time_ps") or 0,
                        (" | %s" % p["remaining"]) if p.get("remaining") else "",
                    ))
        for step_name, choice in (rec.get("choices") or {}).items():
            opts = ", ".join(
                "%s=%s" % (c["key"], c["label"]) for c in choice.get("candidates", [])
            )
            print("    %s 待选择: %s（候选: %s）" % (step_name, choice.get("question"), opts))
            print("      使用: ctl retry %s %s --select <key>" % (name, step_name))
        for ref, gstate in (rec.get("gates") or {}).items():
            if gstate != "released":
                print("    %s 暂停点待放行: ctl skip -q %s %s %s --reason '\''...'\''" % (
                    ref, args.queue, name, ref
                ))
        if rec.get("next_action"):
            print("    下一步: %s" % rec["next_action"])
    return 0


def _next_action(rec: dict) -> str:
    status = rec["status"]
    if status == "failed":
        return "修复后: ctl retry %s [<step>]（--force 从头重跑）" % rec["name"]
    if status == "repair-timeout":
        return "已超时: ctl retry --force %s 从头重跑" % rec["name"]
    if status == "held":
        return "ctl queue release %s" % rec["name"]
    if status == "done":
        return ""
    if rec.get("mode") == "resume":
        return "ctl exec start -q <queue.json>"
    if rec.get("pending_intervention"):
        return "干预已排队，等待 watch 在当前 step 结束后应用"
    return ""


# ----------------------------------------------------------------------
# ctl queue
# ----------------------------------------------------------------------
def ctl_queue(args, log) -> int:
    q = _load_queue(args)
    action = args.queue_action
    if action == "list":
        data = q.load()
        out = [
            {"name": it["name"], "status": it["status"], "slot": it["slot"],
             "attempts": it["attempts"], "note": it["note"]}
            for it in data["items"].values()
        ]
        if args.json:
            emit({"items": out}, True)
        else:
            for it in out:
                print("[%s] %s slot=%s attempts=%s%s" % (
                    it["name"], it["status"], it["slot"], it["attempts"],
                    ("  (%s)" % it["note"]) if it.get("note") else "",
                ))
        return 0
    if action in ("add", "sync"):
        systems_path = q.load()["queue"]["systems"]

    def mutate(data: dict) -> dict:
        if action == "add":
            systems_cfg = load_systems(systems_path)
            for name in _system_names(systems_cfg, args.system):
                if name in data["items"]:
                    raise ConfigError("体系已在队列中: %s" % name)
                system = systems_cfg.system_by_name(name)
                data["items"][name] = new_item(
                    name, system.slot, os.path.join(data["queue"]["work_dir_base"], name)
                )
            return {"added": sorted(args.system or [])}
        if action == "remove":
            missing = [n for n in (args.system or []) if n not in data["items"]]
            if missing:
                raise ConfigError("队列中不存在体系: %s" % missing)
            for name in args.system or []:
                del data["items"][name]
            return {"removed": sorted(args.system or [])}
        if action == "hold":
            for name in args.system or []:
                it = data["items"].get(name)
                if it is None:
                    raise ConfigError("队列中不存在体系: %s" % name)
                if it["status"] in ("running", "done"):
                    raise ConfigError("体系 %s 状态为 %s，无法 hold" % (name, it["status"]))
                it["status"] = "held"
            return {"held": sorted(args.system or [])}
        if action == "release":
            for name in args.system or []:
                it = data["items"].get(name)
                if it is None:
                    raise ConfigError("队列中不存在体系: %s" % name)
                if it["status"] == "held":
                    it["status"] = "queued"
                    it["blocked_since"] = None
            return {"released": sorted(args.system or [])}
        if action == "sync":
            systems_cfg = load_systems(systems_path)
            before = data["items"]
            data["queue"]["slots"] = [dict(s) for s in systems_cfg.slots]
            data["queue"]["concurrency"] = systems_cfg.concurrency
            # 按输入 systems.yaml 顺序重建 items（保留已有 item 的状态），
            # 否则旧队列（如历史排序写入的）sync 后顺序仍然错误。
            new_items = {}
            for system in systems_cfg.systems:
                if system.name in before:
                    item = before[system.name]
                    item["slot"] = system.slot
                else:
                    item = new_item(
                        system.name,
                        system.slot,
                        os.path.join(data["queue"]["work_dir_base"], system.name),
                    )
                new_items[system.name] = item
            data["items"] = new_items
            removed = sorted(set(before) - {s.name for s in systems_cfg.systems})
            return {
                "added": sorted(
                    {s.name for s in systems_cfg.systems} - set(before)
                ),
                "removed": removed,
                "slots": data["queue"]["slots"],
                "concurrency": data["queue"]["concurrency"],
            }
        raise ConfigError("未知队列动作: %s" % action)

    result = q.locked(mutate, timeout=10.0)
    emit(result, args.json)
    if action == "sync" and result.get("removed") and not args.json and log:
        log.warning("已从队列移除（run 目录保留）: %s", result["removed"])
    return 0


# ----------------------------------------------------------------------
# ctl exec
# ----------------------------------------------------------------------
def ctl_exec(args, log) -> int:
    q = _load_queue(args)
    action = args.exec_action
    if action == "start":
        data0 = q.load()
        pid0 = data0["queue"].get("watch_pid")
        if pid0 and _pid_alive(pid0):
            raise ConfigError("watch 已在运行（pid=%s）；ctl exec status 查看" % pid0)
        argv = [sys.executable, MDKIT_SCRIPT, "watch", "--queue", q.path]
        if getattr(args, "interval", None):
            argv += ["--interval", str(args.interval)]
        if getattr(args, "repair_timeout", None):
            argv += ["--repair-timeout", str(args.repair_timeout)]
        if getattr(args, "max_wait", None):
            argv += ["--max-wait", str(args.max_wait)]
        if getattr(args, "safe", False):
            argv.append("--safe")
        log_path = os.path.join(data0["queue"]["work_dir_base"], "watch.log")
        fh = open(log_path, "a", encoding="utf-8")
        proc = subprocess.Popen(
            argv,
            stdout=fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        def record(data: dict) -> dict:
            data["queue"]["watch_pid"] = proc.pid
            data["queue"]["stop_requested"] = False
            data["queue"].pop("stop_requested_before", None)
            return {"watch_pid": proc.pid, "log": log_path, "argv": argv}

        result = q.locked(record, timeout=10.0)
        emit(result, args.json)
        if not args.json and log:
            log.info("watch 已启动（pid=%s，日志 %s）", proc.pid, log_path)
        return 0
    if action == "stop":
        force = bool(getattr(args, "force", False))

        def mark_stop(data: dict) -> dict:
            pid = data["queue"].get("watch_pid")
            already = bool(data["queue"].get("stop_requested_before"))
            data["queue"]["stop_requested"] = True
            data["queue"]["stop_requested_before"] = True
            watch_alive = bool(pid and _pid_alive(pid))
            signaled = []
            if force:
                # --force：直接 SIGKILL mdkit run 及其 gmx mdrun 子进程，
                # 不保存 checkpoint。
                signaled = _signal_run_processes(
                    data["items"], signal.SIGKILL, include_children=True
                )
                if watch_alive:
                    # 让 watch 尽快收尾退出；子进程已被 SIGKILL，watch 的
                    # 二次信号兜底不会再有副作用。
                    os.kill(pid, signal.SIGTERM)
                else:
                    for name in signaled:
                        it = data["items"][name]
                        it["status"] = "failed"
                        it["note"] = "watch 已不在运行，强制终止残留进程"
            elif already:
                # 第二次 stop：向 mdkit run 注入 SIGINT（等同 Ctrl+C），
                # runner 把中断转达给 gmx mdrun，mdrun 在下一个邻居搜索步
                # 优雅停止并写 checkpoint，然后自行退出。
                # 不给 watch 发第二个 SIGTERM：会触发 watch 二次信号的
                # SIGKILL 兜底，违背优雅中断的意图。
                signaled = _signal_run_processes(data["items"], signal.SIGINT)
            elif watch_alive:
                # 第一次 stop：只标记 stop_requested，watch 不再启动新任务，
                # 等当前 mdrun 自然跑完后以 130 退出。
                os.kill(pid, signal.SIGTERM)
            return {
                "watch_pid": pid,
                "watch_alive": watch_alive,
                "stop_requested": True,
                "forced": bool(already),
                "mode": "force" if force else ("interrupt" if already else "graceful"),
                "signaled": signaled,
                "resume_command": (
                    "mdkit ctl resume -q %s%s"
                    % (
                        q.path,
                        "".join(" --system %s" % name for name in signaled),
                    )
                ),
            }

        result = q.locked(mark_stop, timeout=10.0)
        emit(result, args.json)
        if not args.json and log:
            mode = result.get("mode")
            if mode == "force":
                log.info(
                    "已强制终止 mdrun（SIGKILL，不保存 checkpoint）: %s",
                    ", ".join(result["signaled"]) or "无运行体系",
                )
            elif mode == "interrupt":
                log.info(
                    "已向运行中 mdrun 注入 SIGINT（等同 Ctrl+C，gmx 保存 checkpoint 后自行退出）: %s",
                    ", ".join(result["signaled"]) or "无运行体系",
                )
                log.info("续跑命令: %s", result["resume_command"])
            else:
                log.info(
                    "stop 已请求（watch 等当前任务结束后退出；再次 stop 注入 SIGINT 优雅中断，--force 直接终止）"
                )
        return 0
    if action == "status":
        data = q.load()
        pid = data["queue"].get("watch_pid")
        alive = bool(pid and _pid_alive(pid))
        counts = {}
        for it in data["items"].values():
            counts[it["status"]] = counts.get(it["status"], 0) + 1
        out = {
            "watch_pid": pid,
            "watch_alive": alive,
            "stop_requested": bool(data["queue"].get("stop_requested")),
            "counts": counts,
        }
        emit(out, args.json)
        return 0
    raise ConfigError("未知执行动作: %s" % action)


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    # kill(pid, 0) 对僵尸进程同样返回成功；僵尸已退出，不能当作存活，
    # 否则 ctl exec start 会被陈旧的 watch_pid 卡住。
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="ascii", errors="replace") as fh:
            fields = fh.read().split()
        if len(fields) > 2 and fields[2] == "Z":
            return False
    except OSError:
        pass
    return True


def _lock_holder_pid(lock_path: str):
    """Return the pid holding the flock on a run lock file, or None."""
    try:
        fh = open(lock_path, "r", encoding="utf-8")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None  # 锁空闲：无持有者
        except OSError:
            try:
                return int(fh.read().strip())
            except (OSError, ValueError):
                return None
    finally:
        fh.close()


def _child_pids(pid: int) -> list:
    """Direct children of a process (e.g. gmx mdrun under ``mdkit run``).

    gmx 由 CommandRunner 以 ``start_new_session=True`` 启动，是独立的
    会话/进程组，对 ``mdkit run`` 发信号不会到达 gmx，需要单独定位其 pid。
    优先读 /proc/<pid>/task/<pid>/children；不可读时退化为扫描 /proc/*/stat。
    """
    children = []
    try:
        with open(
            "/proc/%d/task/%d/children" % (pid, pid),
            "r",
            encoding="ascii",
            errors="replace",
        ) as fh:
            children = [int(tok) for tok in fh.read().split() if tok.isdigit()]
    except OSError:
        children = []
    if children:
        return children
    try:
        for ent in os.listdir("/proc"):
            if not ent.isdigit():
                continue
            try:
                with open(
                    os.path.join("/proc", ent, "stat"),
                    "r",
                    encoding="ascii",
                    errors="replace",
                ) as fh:
                    fields = fh.read().split()
                if len(fields) > 3 and fields[3] == str(pid):
                    children.append(int(fields[0]))
            except OSError:
                continue
    except OSError:
        pass
    return children


def _signal_run_processes(items: dict, sig: int, include_children: bool = False) -> list:
    """Send a signal to each running ``mdkit run`` process.

    Reads each running item's ``.mdkit.lock`` (flock-held) to find the run
    process. 当 ``include_children`` 为真时（--force），同时对 gmx mdrun
    子进程所在进程组发送同一信号；优雅中断路径只发 ``mdkit run`` 本身，
    由 runner 把中断转达给 gmx（保证 mdrun 只收到一个信号）。
    """
    signaled = []
    for name, item in items.items():
        if item.get("status") != "running":
            continue
        lock_path = os.path.join(item["run_dir"], ".mdkit.lock")
        pid = _lock_holder_pid(lock_path)
        if pid is None or not _pid_alive(pid):
            continue
        # 先定位子进程再杀 run：run 一旦退出，/proc 下的子进程列表
        # 就不可读了，gmx 会变成孤儿继续占用 GPU。
        children = _child_pids(pid) if include_children else []
        try:
            os.kill(pid, sig)
        except OSError:
            continue
        for cpid in children:
            try:
                os.killpg(os.getpgid(cpid), sig)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(cpid, sig)
                except OSError:
                    continue
        signaled.append(name)
    return signaled


# ----------------------------------------------------------------------
# ctl intervention (retry / skip / rollback / clean / force)
# ----------------------------------------------------------------------
def _intervene(q: Queue, name: str, action: str, step=None, force=False,
               reason: str = "", outputs=None, from_step=None, yes=False,
               select=None) -> dict:
    def mutate(data: dict) -> dict:
        item = data["items"].get(name)
        if item is None:
            raise ConfigError("队列中不存在体系: %s" % name)
        run_dir = item["run_dir"]
        if run_locked(run_dir):
            # running: queue the intervention; watch applies after graceful stop
            item["pending_intervention"] = {
                "action": action,
                "step": step,
                "from_step": from_step,
                "force": force,
                "reason": reason,
                "outputs": list(outputs or []),
                "select": select,
                "requested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            return {
                "system": name,
                "action": action,
                "queued": True,
                "note": "体系正在运行，干预将在当前 step 结束后应用"
                + ("（--force 从头重跑）" if force else "（优雅中断 + checkpoint 续跑）"),
            }
        # not running: apply immediately
        if action in ("retry", "rollback"):
            if action == "retry":
                cmd_retry(run_dir, name, step, select=select)
            else:
                cmd_rollback(run_dir, name, step)
        elif action == "skip":
            cmd_skip(run_dir, name, step, reason, list(outputs or []))
        elif action == "clean":
            cmd_clean(run_dir, name, step or from_step, yes=yes)
        else:
            raise ConfigError("未知干预动作: %s" % action)
        item["pending_intervention"] = None
        item["blocked_since"] = None
        item["force"] = force
        item.pop("mode", None)
        item.pop("resume_from", None)
        item["status"] = "ready"
        item["note"] = "干预 %s 已应用" % action
        return {"system": name, "action": action, "queued": False, "status": "ready"}

    return q.locked(mutate, timeout=10.0)


def ctl_retry(args, log) -> int:
    q = _load_queue(args)
    result = _intervene(
        q,
        args.system,
        "retry",
        args.step,
        force=args.force,
        select=getattr(args, "select", None),
    )
    emit(result, args.json)
    return 0


def ctl_resume(args, log) -> int:
    q = _load_queue(args)
    data = q.load()
    selected = args.system or list(data["items"])
    missing = [name for name in selected if name not in data["items"]]
    if missing:
        raise ConfigError("队列中不存在体系: %s" % ", ".join(missing))

    def mutate(queue_data: dict) -> dict:
        prepared = []
        queued = []
        for name in selected:
            item = queue_data["items"][name]
            spec = {
                "action": "resume",
                "step": None,
                "from_step": args.from_step,
                "force": False,
                "reason": "",
                "outputs": [],
                "select": None,
                "requested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if run_locked(item["run_dir"]):
                item["pending_intervention"] = spec
                queued.append(name)
            else:
                item["mode"] = "resume"
                item["resume_from"] = args.from_step
                item["status"] = "ready"
                item["blocked_since"] = None
                item["pending_intervention"] = None
                prepared.append(name)
        return {
            "systems": selected,
            "prepared": prepared,
            "queued": queued,
            "from": args.from_step,
            "next": "mdkit ctl exec start -q %s" % q.path,
        }

    result = q.locked(mutate, timeout=10.0)
    emit(result, args.json)
    return 0


def ctl_force(args, log) -> int:
    q = _load_queue(args)
    result = _intervene(
        q,
        args.system,
        "retry",
        args.step,
        force=True,
        select=getattr(args, "select", None),
    )
    emit(result, args.json)
    return 0


def ctl_skip(args, log) -> int:
    q = _load_queue(args)
    result = _intervene(
        q, args.system, "skip", args.step, reason=args.reason, outputs=args.output
    )
    emit(result, args.json)
    return 0


def ctl_rollback(args, log) -> int:
    q = _load_queue(args)
    result = _intervene(q, args.system, "rollback", args.step, force=args.force)
    emit(result, args.json)
    return 0


def ctl_clean(args, log) -> int:
    q = _load_queue(args)
    result = _intervene(
        q, args.system, "clean", from_step=args.from_step, yes=args.yes
    )
    emit(result, args.json)
    return 0
