"""Local entry point for Remote diagnostics and verified Windows repair."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

import httpx

from orchestrator.process_execution import decode_process_output
from remote.api.peer_connectivity import LOCAL_PATH
from remote.peer.base import is_valid_instance_id, normalize_instance_id


async def verify_peer(peer: str, port: int, *, tls: bool) -> dict:
    scheme = "https" if tls else "http"
    target = f"{scheme}://127.0.0.1:{port}{LOCAL_PATH}/{quote(peer, safe='')}"
    try:
        async with httpx.AsyncClient(verify=False, trust_env=False, timeout=9) as client:
            response = await client.post(target)
            if response.status_code == 404:
                return {"status": "unverified", "peer_verified": False,
                        "error": "local_peer_verification_unavailable"}
            result = response.json()
            if isinstance(result, dict):
                return result
    except (httpx.HTTPError, ValueError):
        pass
    return {"status": "unverified", "peer_verified": False, "error": "local_remote_unavailable"}


def apply_windows_repair(*, hashi_root: Path, port: int, tls: bool) -> dict:
    if os.name != "nt":
        return {"repaired": False, "error": "windows_repair_required"}
    code_root = Path(__file__).resolve().parents[1]
    controller = code_root / "bin" / "hashi_remote_ctl.ps1"
    argv = ["powershell.exe", "-NoProfile", "-File", str(controller), "doctor", "-Repair", "-Json",
            "-HashiRoot", str(hashi_root), "-CodeRoot", str(code_root), "-Python", sys.executable,
            "-Port", str(port)]
    if not tls:
        argv.append("-NoTls")
    try:
        run = subprocess.run(argv, capture_output=True, timeout=90, check=False)
        receipt = json.loads(decode_process_output(run.stdout).lstrip("\ufeff"))
        repair = receipt.get("repair") if isinstance(receipt, dict) else None
        if isinstance(repair, dict) and repair.get("repaired") is True and run.returncode in {0, 2}:
            readiness = receipt.get("lan_readiness") or {}
            local_id = normalize_instance_id(readiness.get("instance_id"))
            if is_valid_instance_id(local_id) and receipt.get("remote_port") == port:
                return {"repaired": True, "instance_id": local_id}
            return {"repaired": True, "error": "repair_target_unverified"}
        if isinstance(repair, dict) and repair.get("uac_declined") is True:
            return {"repaired": False, "error": "uac_declined"}
    except subprocess.TimeoutExpired:
        return {"repaired": False, "error": "repair_outcome_unknown"}
    except (OSError, ValueError):
        pass
    return {"repaired": False, "error": "local_repair_failed"}


async def run_check(peer: str, port: int, *, tls: bool, repair_root: Path | None = None) -> tuple[int, dict]:
    if repair_root is None:
        result = await verify_peer(peer, port, tls=tls)
        return (0 if result.get("status") == "connected" else 2), result

    receipt = await asyncio.to_thread(apply_windows_repair, hashi_root=repair_root, port=port, tls=tls)
    if receipt.get("repaired") is not True:
        return 4, {"status": "repair_failed", "repair": receipt}
    local_id = receipt.get("instance_id")
    if not local_id:
        return 2, {"status": "repair_applied_unverified", "repair": receipt}
    connectivity = await verify_peer(peer, port, tls=tls)
    forward = connectivity.get("forward") or {}
    reverse = connectivity.get("reverse") or {}
    target = normalize_instance_id(peer)
    # A different Remote on the requested port cannot verify this repair.
    verified = (
        connectivity.get("status") == "connected" and connectivity.get("peer_verified") is True
        and (forward.get("source"), forward.get("target"), forward.get("state")) == (local_id, target, "ok")
        and (reverse.get("source"), reverse.get("target"), reverse.get("state")) == (target, local_id, "ok")
    )
    return (0 if verified else 2), {
        "status": "repair_verified" if verified else "repair_applied_unverified",
        "repair": {"applied": True, "verified": verified},
        "connectivity": connectivity,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Check both directions of a known LAN Remote connection.")
    parser.add_argument("peer", help="Known peer instance ID")
    parser.add_argument("--port", type=int, required=True, help="This instance's Remote port")
    parser.add_argument("--tls", action="store_true", help="Local Remote uses HTTPS")
    parser.add_argument("--repair", type=Path, metavar="HASHI_ROOT",
                        help="Apply the existing Windows doctor repair for this instance, then verify from the peer")
    args = parser.parse_args()
    if not 0 < args.port < 65536:
        parser.error("--port must be between 1 and 65535")
    code, result = asyncio.run(run_check(args.peer, args.port, tls=args.tls, repair_root=args.repair))
    print(json.dumps(result, ensure_ascii=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
