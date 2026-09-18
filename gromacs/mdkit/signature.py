"""Signature / provenance helpers."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Dict, Optional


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
    return hashlib.sha256(_stable_json(params).encode("utf-8")).hexdigest()


def inputs_signature(input_hashes: Dict[str, str]) -> str:
    return hashlib.sha256(_stable_json(input_hashes).encode("utf-8")).hexdigest()


# 失败处置策略，不影响任何计算结果，因此不参与签名：把它算进去会
# 让「改一下出错后怎么办」把已完成的长跑 MD 判为 stale 重算。
SIGNATURE_EXCLUDED_PARAMS = ("on_failure",)


def step_signature(
    step_name: str,
    step_version: str,
    params: dict,
    input_hashes: Dict[str, str],
    mdp_info: Optional[dict] = None,
) -> str:
    signed_params = {
        k: v for k, v in (params or {}).items()
        if k not in SIGNATURE_EXCLUDED_PARAMS
    }
    payload = {
        "step": step_name,
        "version": step_version,
        "params": signed_params,
        "inputs": input_hashes,
        "mdp": mdp_info,
    }
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()
