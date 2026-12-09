"""Compare the fixture-backed Go and Python /health handlers over loopback."""
import argparse
import asyncio
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import site
import socket
from statistics import median
import subprocess
import sys
import tempfile
import threading
from time import perf_counter
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
LANE = ROOT.parent
sys.path.insert(0, str(ROOT))

import httpx
import uvicorn
from remote.api import server

FIXTURE = Path(__file__).with_name("python_health.json")


class Memory(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
        *[(name, ctypes.c_size_t) for name in (
            "peakWorkingSet", "workingSet", "quotaPeakPaged", "quotaPaged", "quotaPeakNonPaged",
            "quotaNonPaged", "pagefile", "peakPagefile", "privateCommit",
        )],
    ]


def process_mib(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD]
    handle = kernel.OpenProcess(0x0410, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        memory = Memory()
        memory.cb = ctypes.sizeof(memory)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"working_mib": round(memory.workingSet / 2**20, 3),
                "private_commit_mib": round(memory.privateCommit / 2**20, 3)}
    finally:
        kernel.CloseHandle(handle)


def serve_python():
    scenario = json.loads(FIXTURE.read_text(encoding="utf-8"))[0]["snapshot"]
    protocol = SimpleNamespace(
        get_peer_view=lambda peer: peer,
        get_protocol_status=lambda: {"local_network_profile": scenario["profile"],
                                     "discovery": scenario["discovery"],
                                     "capabilities": scenario["capabilities"],
                                     "credential": scenario["credential"]},
    )
    with tempfile.TemporaryDirectory(dir=LANE) as state, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        pairing = SimpleNamespace(lan_mode=False, auto_approve=False, token_ttl_seconds=30)
        app = server.create_app(scenario["instance"], pairing, None, hashi_root=state,
                                peer_registry=SimpleNamespace(get_peers=lambda: scenario["peers"]),
                                protocol_manager=protocol)
        server._HASHI_LIVENESS_STATE = {"hashi_state": "inactive", "hashi_running": False}
        print(f"http://127.0.0.1:{listener.getsockname()[1]}/health", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical", lifespan="off")).run(
            sockets=[listener],
        )


def endpoint_for(process):
    lines = []
    def read():
        for line in process.stdout:
            if "http://127.0.0.1:" in line:
                lines.append(line[line.index("http://"):].strip())
                return
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(10)
    if not lines:
        raise RuntimeError("fixture did not report a local endpoint")
    return lines[0]


def benchmark(binary):
    result = {"scope": "trusted synthetic snapshot over persistent loopback HTTP, 20 warm-up and 120 samples"}
    for device, command in (
        ("python", [sys._base_executable, "-B", __file__, "--serve-python"]),
        ("go", [str(binary), "-fixture", "ready"]),
    ):
        with tempfile.TemporaryDirectory(dir=LANE) as scratch:
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join(site.getsitepackages())
            with subprocess.Popen(command, cwd=scratch, env=env, text=True, stdout=subprocess.PIPE) as process:
                try:
                    url = endpoint_for(process)
                    with httpx.Client(timeout=2, trust_env=False) as client:
                        for _ in range(20):
                            response = client.get(url)
                            response.raise_for_status()
                            assert response.json()["trusted_view"]
                        samples = []
                        for _ in range(120):
                            start = perf_counter()
                            response = client.get(url)
                            samples.append(round((perf_counter() - start) * 1000, 4))
                            response.raise_for_status()
                        result[device] = {"median_ms": round(median(samples), 4),
                                          "p95_ms": sorted(samples)[113],
                                          **process_mib(process.pid), "samples_ms": samples}
                finally:
                    process.terminate()
                    process.wait(timeout=5)
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve-python", action="store_true")
    parser.add_argument("--go-binary", type=Path, default=LANE / "hashi-remote-fixture.exe")
    args = parser.parse_args()
    if args.serve_python:
        serve_python()
    else:
        benchmark(args.go_binary.resolve())
