# Trial starter (lightweight Windows bootstrap)

A downloadable zip of roughly **5 KB** that turns a warm lead into a running HASHI
in a couple of minutes: no Node/npm build, no system Python, no admin rights, no
installer framework. It matches the P3 card
`hashi/feat/lightweight-windows-bootstrap-installer-20261202`.

```
一键启动.cmd        one double-click entry point
bootstrap.ps1       the whole starter (~170 lines, PS 5.1 compatible)
trial.env.sample    copy to trial.env, fill per customer
agents.trial.json   single-agent template written into the instance
```

## What it does

1. Validates `trial.env` (required keys, SHA-256 pins, expiry, placeholders).
2. Downloads pinned `uv`, portable Node, the HASHI source zip and the prebuilt
   Workbench bundle. Every file is hash-checked before it is used; a mismatch
   aborts the run.
3. Creates an **isolated** Python 3.12 environment with `uv` and installs
   `requirements.txt` into it. No system Python, PATH or registry is touched.
4. Writes the instance config: `secrets.json` gets only the per-customer trial
   key, `agents.json` comes from `agents.trial.json`.
5. Starts the core (`python -I -B main.py --bridge-home <instance>`), waits for
   `/api/health`, then starts Workbench on `127.0.0.1:<port>` and opens it.
6. Writes `trial-state.json` (customer, expiry, pid, log paths).

Everything lands under `%LOCALAPPDATA%\HashiTrial`. Uninstall = delete that one
folder. `bootstrap.ps1 -DryRun` validates config and prints the plan without
network access or writes.

## Cutting a customer package

1. Build once per release: create the Workbench prebuilt bundle zip
   (`server/`, `dist/`, `package.json`, bundled deps). Do **not** ship sources
   that need `npm install`.
2. Compute `Get-FileHash -Algorithm SHA256` for each payload and write the pins
   into `trial.env`.
3. Issue a scoped DeepSeek trial key ($1-2 cap, short expiry) and put it in
   `trial.env` only. Main product keys never leave the operator's machine.
4. Zip `一键启动.cmd`, `bootstrap.ps1`, `trial.env`, `agents.trial.json`.
5. Keep `GITHUB` access read-only for the two repos the payloads come from, or
   serve the assets from public releases. A token, if any, is passed through
   `HASHI_TRIAL_GITHUB_TOKEN` and is never written by the starter.

## Boundaries (honest)

- The scripts print ASCII only, so a Chinese Windows console cannot garble them.
- This package does **not** provision the packaged HER provider runtime. A real
  trial payload must include it; when it is missing the core logs it and the
  starter stops at step 7 with the log path instead of claiming success.
- Verified in this repository: PowerShell parse, config validation, dry-run
  plan, size and secret hygiene (see `tests/test_trial_starter_package.py`).
  A true end-to-end install still needs one clean Windows machine, the real
  release assets and a real trial key.
- Not included on purpose: auto-update, service registration, uninstaller,
  multi-agent setup, or any configuration wizard.
