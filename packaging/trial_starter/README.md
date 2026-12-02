# Trial starter (lightweight Windows bootstrap)

A downloadable zip of roughly **6 KB** that turns a warm lead into a running HASHI
in a couple of minutes: no npm build, no system Python, no admin rights, no
installer framework. It matches the P3 card
`hashi/feat/hashi/lightweight-windows-bootstrap-installer-20261202`.

```
一键启动.cmd        one double-click entry point
bootstrap.ps1       the whole starter (~200 lines, PS 5.1 compatible)
trial.env.sample    copy to trial.env, fill per customer
agents.trial.json   single-agent template written into the instance
```

## Why it downloads the portable image instead of building a venv

The core refuses to start from a hand-made environment: `main.py` loads
`runtime/hashi-runtime-release.json` (`sys.prefix.parent`) and admits two
**qualified** roles (Core host + Functions) whose file tables it re-hashes. A
plain `uv venv` produces neither, so a bare-python install stops before the
backend ever listens.

So the starter consumes the **official portable program image** — the same
release artifact the USB package ships — and runs the same canonical
qualification the official installer runs (`scripts/qualify_portable_runtime.py`
`expand-bundle` → `qualify-installed`). The runtime is therefore the shipped,
already-packaged one, and the trial template's packaged HER provider runtime
travels with it.

## What it does

1. Validates `trial.env`: required keys, 64-hex SHA-256 pins, expiry,
   placeholders, and that every URL is an **immutable versioned asset**
   (a `refs/heads/`, `/archive/main`, `/latest/` URL is refused — a pin means
   nothing if the bytes behind it can move).
2. Downloads the pinned image, verifies the SHA-256, expands it.
3. Expands the packed Core interpreter using the capsule's own file table: every
   member must be listed and must hash to its recorded digest.
4. Qualifies both shipped runtimes in place, producing the release selector the
   core requires.
5. Downloads pinned Node and the prebuilt Workbench bundle. Each program folder
   is stamped with the pin it was built from: when a payload is re-published and
   the pin changes, the folder is rebuilt from the new bytes instead of reusing
   the old program, while `data/` (instance state, workspaces) is left alone.
6. Writes the instance config: `secrets.json` carries the per-customer trial key
   plus the shared token; `agents.json` comes from `agents.trial.json` with the
   backend and Remote ports patched in. The agent filter passed to `main.py` is
   read from that template, so the agent it ships is the agent that starts.
7. Starts **Remote** on `HASHI_REMOTE_PORT` (default 18767, loopback, no TLS, no
   mDNS) and waits for `/health`.
8. Starts the backend on `HASHI_BACKEND_PORT` (default 18800) and waits for
   `/api/health`.
9. Starts Workbench on `HASHI_WEB_PORT` (default **18802**) with exactly one
   connection (`trial` → **Remote**, not the backend), using the same shared
   token Remote reads from the instance secrets file.
10. Proves the chain before claiming success: the trial agent's overview must
    answer through the web UI, `active_connection` must be `trial`, and the
    authenticated `instance_id` must be `HASHI-TRIAL`. Only then does it open the
    browser and write `trial-state.json`.

Workbench never speaks to the Core API directly — it goes through Remote's
authenticated `/workbench/v1/proxy/api/…` relay, which signs every request with
the shared token. Pointing the connection at the backend port, or leaving the
token unset, ends in a 503 before a single request leaves the machine.

All three services therefore use **different** ports: the core binds its own
`workbench_port` and serves `/api/health` there, so reusing that port for the UI
makes the second listener fail on Windows (WSAEADDRINUSE 10048).

Everything lands under `%LOCALAPPDATA%\HashiTrial`. Uninstall = delete that one
folder; nothing else is written (no `%APPDATA%\uv`, no registry, no PATH).
`bootstrap.ps1 -DryRun` validates config and prints the plan without network
access or writes. `-NoLaunch` skips opening the browser.

## Cutting a customer package (publishing the payloads)

1. Build the official portable image once per release
   (`packaging/portable_windows/build.py`). That image already contains
   `app/hashi/`, `runtime/` (Core + Functions + media sidecars) and
   `runtime/role-capsule.json`.
2. Publish it as a **release asset**, not as a branch archive. The asset file is
   a positional argument, not `--attach`:
   `gh release create v<version> .\hashi-portable-<version>.zip -R Bazza1982/HASHI -t "HASHI <version>" -n "portable image"`,
   then note the numeric asset id from
   `GET /repos/Bazza1982/HASHI/releases/tags/v<version>` and pin
   `https://api.github.com/repos/Bazza1982/HASHI/releases/assets/<id>`.
   Private assets are downloaded with `HASHI_TRIAL_GITHUB_TOKEN` (read-only) and
   `Accept: application/octet-stream`; the starter never writes the token, and it
   only ever sends it to `https://api.github.com/repos/Bazza1982/…/releases/assets/<id>`
   for the two allowed repositories. Any other host — or another repository on
   the same host — is refused before the request is made.
3. Do the same for the Workbench prebuilt bundle zip (`server/`, `ui/dist`,
   `package.json`, bundled deps) — never `npm install` on the customer machine.
4. Pin Node from `https://nodejs.org/dist/v<version>/node-v<version>-win-x64.zip`.
5. Compute `Get-FileHash -Algorithm SHA256` for each payload and write the pins
   into `trial.env`. Bump the release, not the file behind the same URL.
6. Issue a scoped DeepSeek trial key ($1-2 cap, short expiry) into `trial.env`
   only. Main product keys never leave the operator's machine.
7. Zip `一键启动.cmd`, `bootstrap.ps1`, `trial.env`, `agents.trial.json`.

## Boundaries (honest)

- The script prints ASCII only, so a Chinese Windows console cannot garble it.
- The trial runs **without** administrator rights. If a future core revision
  starts requiring elevation, the starter fails loudly at the health step rather
  than silently half-installing.
- Verified in this repository: PowerShell parse, config/provenance guards,
  dry-run plan, size and secret hygiene (`tests/test_trial_starter_package.py`).
  A true end-to-end install still needs one clean Windows machine, the real
  release assets and a real trial key; no such run is claimed here.
- Not included on purpose: auto-update, service registration, uninstaller,
  multi-agent setup, or any configuration wizard.
