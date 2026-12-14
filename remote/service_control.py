"""Local cold cutover for a Linux service that owns its Core child."""

import json
import os
from pathlib import Path
import socket
import struct


def request_replacement(endpoint, home, old_pid):
    if not home or type(old_pid) is not int or old_pid <= 1:
        raise ValueError("Missing supervised Core identity")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(5)
        client.connect(endpoint)
        pid, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.geteuid():
            raise PermissionError("Unexpected service owner")
        client.sendall(json.dumps([str(Path(home).resolve()), old_pid]).encode())
        if client.recv(32) != b"accepted":
            raise RuntimeError("Service rejected stale Core identity")
    # The existing Remote verifier still requires changed Core PID, instance,
    # runtime contract, generation and Backend API health before success.
    return {"pid": pid, "command": ["service-replace"], "log_path": None,
            "launcher_kind": "linux-service", "platform": "linux"}
