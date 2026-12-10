"""Signature / provenance helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from typing import Dict, Optional

from mdkit.cliargs import parse_options


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# 超过这个大小的输出不计算 sha256（一条生产轨迹可达上百 GB，而当前
# 没有任何地方读回该校验），改记 size + mtime 作为溯源信息。
OUTPUT_HASH_MAX_BYTES = 64 * 1024 * 1024


def output_record(path: str) -> dict:
    """Provenance record for one step output.

    Always records ``path``/``size``/``mtime``; adds ``sha256`` for files
    at or below ``OUTPUT_HASH_MAX_BYTES``. Directories are marked ``dir``.
    """
    path = os.path.abspath(path)
    if os.path.isdir(path):
        return {"path": path, "sha256": None, "dir": True}
    try:
        st = os.stat(path)
        size, mtime = st.st_size, round(st.st_mtime, 3)
    except OSError:
        size, mtime = None, None
    digest = None
    if size is not None and size <= OUTPUT_HASH_MAX_BYTES:
        digest = sha256_file(path)
    return {
        "path": path,
        "sha256": digest,
        "size": size,
        "mtime": mtime,
    }


def _stable_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def params_signature(params: dict) -> str:
    return hashlib.sha256(
        _stable_json(_canonical_params(params)).encode("utf-8")
    ).hexdigest()


def inputs_signature(input_hashes: Dict[str, str]) -> str:
    return hashlib.sha256(_stable_json(input_hashes).encode("utf-8")).hexdigest()


# 失败处置策略、执行资源和运行时限不影响计算结果，因此不参与签名。
# 否则队列换槽位、调整线程数或超时也会让已完成的长跑 MD 被误判为 stale。
SIGNATURE_EXCLUDED_PARAMS = (
    "on_failure",
    "nt",
    "gpu_id",
    "rdd",
    "timeout",
    "continue_cpt",
)

# 这些 mdrun 选项只决定任务如何分配到 CPU/GPU，不决定模拟协议。
# extra_args 在 batch 模式下混有槽位参数，必须在签名前按选项拆分后再过滤。
SIGNATURE_EXCLUDED_MDRUN_OPTIONS = frozenset({
    "-nt",
    "-ntmpi",
    "-ntomp",
    "-ntomp_pme",
    "-ntomp-pme",
    "-pin",
    "-pinoff",
    "-pinoffset",
    "-gpu_id",
    "-gputasks",
    "-gpu_tasks",
    "-dd",
    "-ddorder",
    "-npme",
    "-rdd",
})


def _without_execution_args(extra_args) -> str:
    """Remove execution-resource options while preserving scientific args."""
    if not isinstance(extra_args, str) or not extra_args:
        return ""
    try:
        argv = shlex.split(extra_args)
        signed = [
            (name, value)
            for name, value in parse_options(argv)
            if (
                "-" + name.lstrip("-").split("=", 1)[0]
                not in SIGNATURE_EXCLUDED_MDRUN_OPTIONS
            )
        ]
        return shlex.join(
            token
            for name, value in signed
            for token in ((name,) if value is None else (name, value))
        )
    except ValueError:
        # Let the step's normal argument validation report malformed quoting.
        return extra_args


def _canonical_params(params: dict) -> dict:
    signed = {
        k: v for k, v in (params or {}).items()
        if k not in SIGNATURE_EXCLUDED_PARAMS
    }
    if not signed.get("grompp_args"):
        signed.pop("grompp_args", None)
    if "extra_args" in signed:
        signed["extra_args"] = _without_execution_args(signed["extra_args"])
    return signed


def step_signature(
    step_name: str,
    step_version: str,
    params: dict,
    input_hashes: Dict[str, str],
    mdp_info: Optional[dict] = None,
) -> str:
    signed_params = _canonical_params(params)
    payload = {
        "step": step_name,
        "version": step_version,
        "params": signed_params,
        "inputs": input_hashes,
        "mdp": mdp_info,
    }
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()
