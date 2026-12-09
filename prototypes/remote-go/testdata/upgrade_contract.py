"""Exercise independent process promotion and rollback of versioned Go fixtures."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

import httpx


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


@contextmanager
def start(command, cwd):
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, text=True) as child:
        addresses = []

        def read():
            for line in child.stdout:
                match = re.search(r"http://127\.0\.0\.1:[0-9]+", line)
                if match:
                    addresses.append(match.group())
                    return

        probe = threading.Thread(target=read, daemon=True)
        probe.start()
        try:
            probe.join(12)
            if not addresses:
                raise RuntimeError(f"Process {child.pid} did not report a loopback address")
            yield child.pid, addresses[0]
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=8)


class RuntimeSelection:
    def __init__(self, root, client):
        self.root = root
        self.client = client
        self.state = root / "runtime.json"
        self.running = ExitStack()
        self.endpoint = None

    def selected(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def write(self, active, previous):
        next_state = self.root / "runtime.pending.json"
        with next_state.open("w", encoding="utf-8") as pending:
            json.dump({"active": active, "previous": previous}, pending)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(next_state, self.state)

    def promote(self, directory):
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        binary = directory / "hashi-remote.exe"
        if digest(binary) != manifest["sha256"]:
            raise ValueError("published file hash does not match manifest")
        with ExitStack() as candidate:
            endpoint = candidate.enter_context(start([str(binary), "-fixture", manifest["fixture"]], self.root))
            response = self.client.get(endpoint[1] + "/health")
            assert response.headers["X-Hashi-Fixture-Release"] == directory.name
            if response.status_code != 200 or response.json()["status"] != "ready":
                return False
            previous = self.selected()["active"] if self.state.exists() else None
            self.write(directory.name, previous)
            previous_process = self.running
            self.running = candidate.pop_all()
            self.endpoint = endpoint
            previous_process.close()
            return True

    def close(self):
        self.running.close()


def run(binaries, node, scratch):
    with tempfile.TemporaryDirectory(dir=scratch) as location:
        root = Path(location)
        releases = root / "releases"
        releases.mkdir()
        sentinel = root / "workbench-process.cjs"
        sentinel.write_text("""
const http = require("node:http");
const server = http.createServer((request, response) => response.end(String(process.pid)));
server.listen(0, "127.0.0.1", () => console.log("http://127.0.0.1:" + server.address().port));
""", encoding="utf-8")
        with (start([str(node), str(sentinel)], root) as (workbench_pid, workbench_url),
              httpx.Client(timeout=4, trust_env=False) as client, ExitStack() as cleanup):
            runtime = RuntimeSelection(root, client)
            cleanup.callback(runtime.close)
            assert client.get(workbench_url).text == str(workbench_pid)
            receipts, hashes = [], set()
            for version, fixture in (("g1", "ready"), ("g2", "ready"), ("g3", "ready"), ("bad", "degraded")):
                directory = releases / version
                directory.mkdir()
                src = binaries / f"{version}.exe"
                staged = directory / "hashi-remote.exe"
                shutil.copyfile(src, staged)
                hashes.add(digest(src))
                (directory / "manifest.json").write_text(json.dumps({
                    "sha256": digest(src), "fixture": fixture,
                }), encoding="utf-8")
                previous_endpoint = runtime.endpoint
                promoted = runtime.promote(directory)
                assert promoted == (version != "bad")
                state = runtime.selected()
                if version == "bad":
                    assert runtime.endpoint == previous_endpoint
                    assert state == {"active": "g3", "previous": "g2"}
                else:
                    assert state["active"] == version
                pid, url = runtime.endpoint
                health = client.get(url + "/health")
                assert health.headers["X-Hashi-Fixture-Release"] == state["active"]
                assert health.json()["status"] == "ready"
                assert pid != workbench_pid and client.get(workbench_url).text == str(workbench_pid)
                receipts.append({"candidate": version, "promoted": promoted, **state})
            assert len(hashes) == 4
            assert runtime.promote(releases / runtime.selected()["previous"])
            assert runtime.selected() == {"active": "g2", "previous": "g3"}
            assert client.get(runtime.endpoint[1] + "/health").headers["X-Hashi-Fixture-Release"] == "g2"
            assert client.get(workbench_url).text == str(workbench_pid)
            print(json.dumps({
                "generations": receipts, "rollback": runtime.selected(), "distinct_binaries": len(hashes),
                "separate_processes": True, "workbench_scope": "independent Node process sentinel",
                "remote_scope": "Go synthetic runtime fixture packages",
            }))


parser = argparse.ArgumentParser()
parser.add_argument("--binaries", type=Path, required=True)
parser.add_argument("--node", type=Path, required=True)
parser.add_argument("--scratch", type=Path, required=True)
args = parser.parse_args()
run(args.binaries.resolve(), args.node.resolve(), args.scratch.resolve())
