# HASHI Portable Windows x64

This builder produces an allowlisted, self-contained Windows installation
bundle for a USB drive whose total capacity is 957,000,000 bytes. It does not
write to or format a USB device.

Core v5 bundles independently qualified Core and Functions interpreters. The
Functions interpreter, speech resources, OCR resources and runtime tools travel
in lossless LZMA ZIP payloads. Core uses a native-supported Deflate ZIP: the
Windows installer verifies the archive and every extracted Core file before
using Python, with streaming SHA-256 independent of PowerShell module discovery.
Then the canonical qualifier verifies/expands the remaining
payloads. No runtime selection is published at this stage. The executable
Function catalogue stays expanded.
The capsule retains every uncompressed file hash and runtime identity. Before
changing an existing installation, staging verifies archive bytes and the full
expanded file sets. Missing, extra, redirected, altered or unsafe members fail
closed. Qualification requires completely expanded files at the final path;
archives alone cannot select or start a runtime. No environment is upgraded in
place. Payloads preserve the existing speech model and package versions.

The transfer image keeps the same 957 MB hard limit and 32 KiB allocation check.
The destination PC needs additional space for expanded payloads, staging and
the complete previous installation; the installer checks that budget first.

The USB is installation and transfer media, not the runtime disk. The user
runs `Install_HASHI_On_This_PC.bat`, approves Windows administrator access, and
the installer copies and verifies the complete program, private Python runtime,
and clean configuration templates to:

```text
C:\HASHI-Portable\
```

The 957 MB image does not bundle the large Level 2 PII detector. Once the
local installation is complete, run
`Enable_Privacy_Level2_On_This_PC.bat` from that local folder as administrator
with network access. It creates and checks an isolated runtime in the local
`data` tree. The launcher then selects that interpreter automatically. Repeat
the check after a program update before relying on Level 2. If installation or
readiness fails, Level 2 stays unavailable and its outbound gate fails closed.
No privacy setting is enabled automatically.

Copying uses a unique staging directory on the selected destination drive. The
installer verifies the static program image against `SHA256SUMS.txt`, verifies
mutable files against their authoritative source, writes an identity-bound
ownership marker, and only then activates the staging directory. A valid older
installation is moved to the rollback slot; the new version adopts a verified
copy of its local data. The same bundle performs no copy and only repairs
shortcuts. An invalid, incomplete, linked, or differently owned destination
fails closed.

The public image contains no concrete HASHI instance identity, conversation,
credential, or source-machine path. First installation generates the local
instance identity and identity-lineage ID on the destination PC, creates fresh
local and Remote authentication tokens, and asks for the installation/initial
runtime language. Runtime language changes remain in the local data tree.

The installer creates two Windows shortcuts on the invoking user's desktop:
`Start HASHI` and `Stop HASHI`. Each shortcut targets
the corresponding batch launcher inside the local installation, so it cannot
become stale after the USB is removed. First installation reports real copy and
verification percentages. After success, the same elevated visible window
shows “Press any key to launch HASHI / 按任意键启动 HASHI” and opens the default
TUI without another menu. HASHI and all child runtime processes inherit the
administrator token. Installation success and subsequent startup failure are
reported independently.

If the unelevated launcher fails, its popup identifies the failed preparation or
elevation step and a local diagnostic reference. A cancelled UAC request is known
not to have started the elevated child. Other errors after launch was requested
remain unconfirmed; check existing windows and state before another attempt.
The popup gives the per-user diagnostic JSON path only when writing it succeeded.
The record contains safe categories and process-error codes, not raw exceptions,
installation arguments, tokens or source-machine paths.

Local API discovery is strict. HASHI always binds its Backend API to
`127.0.0.1`, prefers the configured port, and asks Windows for a free port if
that port is occupied. Once health and instance identity are verified, the
launcher atomically writes PID, process start time, actual API port, Portable
identity, HASHI instance identity, build identity, and a random launch nonce to
`data\state\local-endpoint.json`. TUI, Diagnose, and Stop use that
record; they do not scan adapters, guess WSL gateways, or fall back to a
`172.x` address. Logs are always resolved from the local copy at
`data\logs\bridge.log`.

`Uninstall_HASHI_From_This_PC.bat` may be run from the transfer image or the
verified local installation. It requests confirmation, stops only processes whose executable or dedicated
browser profile belongs to the validated local installation, removes the two
known shortcuts, and deletes only the exact marked local directory. A marker,
Portable identity, build identity, target path, or reparse-point mismatch stops
the uninstall without deletion. Uninstall permanently deletes the local
conversations, settings, logs, and plaintext API keys; it does not alter the
USB bundle.

The image contains HERV3, official DeepSeek defaults, configurable Qwen via
the official DashScope OpenAI-compatible endpoint, TUI, the HASHI Backend API,
Remote/LAN/HChat, Scheduler, Nagare, Superloops, browser/desktop
tools, Tesseract OCR, FFmpeg, Edge TTS, installed Windows SAPI voices, and one
Chinese Piper voice. The standard deployment's local Kokoro/Torch runtime is
intentionally omitted because it cannot fit within this artifact's enforced
957 MB capacity. It uses the
host Edge or Chrome and does not bundle Electron or Chromium. There is no CLI
Engine, local LLM, semantic vector runtime, system Python or Node installation,
global PATH change, Windows service, registry installation, or ProgramData
runtime cache. The retired Workbench frontend and Node server are not included.

Only the official DeepSeek model list is pre-populated. Other configurable
providers, including Qwen, start without packaged model choices and must be
completed by the user after installation. Image validation fails closed if a
public bundle contains credentials or pre-populated non-DeepSeek models.

The launched runtime is Windows-native-only: its isolated process environment
includes the system Windows PowerShell directory explicitly, while Bash/WSL
shell selection and direct WSL launcher execution are blocked. A missing native
Windows executor therefore fails visibly instead of crossing into WSL.

Remote discovery remains visible on the LAN. Pairing is approved in one click,
then protected operations require the issued bearer token, which expires after
seven days; the LAN itself is not treated as authenticated.

Build from the HASHI repository root with **CPython 3.12 (x64)** in a native
Windows PowerShell window:

```powershell
# 1. List the installed interpreters and their paths.
py -0p

# 2. Run the builder with that CPython 3.12 x64 interpreter path explicitly.
& "<CPython 3.12 x64 path>" packaging\portable_windows\build.py `
  --expected-revision <full-commit-id> `
  --expected-tree <full-tree-id>
```

The builder itself must run on CPython 3.12 (x64). The pinned standalone
runtime, the standard dependency lock and the Function hashes lock are all
3.12-only, so any other interpreter is refused immediately with an actionable
message instead of failing later at the runtime-contract check.

`py -3.12 ...` only works when the launcher itself can select that install.
`py -0p` also lists runtimes registered by other distributions (for example
Astral/uv); the launcher cannot start those by tag, and `py -3.12` exits with
code 103 instead. In that case pass the path printed by `py -0p` directly, as
shown above.

The builder uses an existing `7z`/`7zz` command when one is available. On a
Windows host without 7-Zip, it downloads the hash-pinned official 7-Zip MSI
and administratively extracts a build-only copy into the temporary staging
area; it does not install 7-Zip on the PC.

The expected Git identities are optional for local development and required
for a release build. Before downloading or staging an image, the builder
checks them against the clean source worktree and verifies that the Portable
hash lock contains every dependency from the runtime policy's standard lock
at the exact approved version. It checks the source identity again before the
staging directory is published.

The default build is public and contains no credentials. To privately finalize
an image with one user-supplied DeepSeek key, put only that key in a protected
file and pass `--private-deepseek-key-file <path>`. The key is never accepted as
a command-line value and is never printed. No source `secrets.json`,
DashScope/OpenRouter key, Remote shared token, identity, or conversation is
copied. Private finalization creates independent local authentication tokens;
first installation rotates the local tokens again for the destination PC.

Re-running Install with a different verified bundle performs an update. Static
program/runtime files come from the new bundle while the complete authoritative
local `data` tree—identity, lineage, language, settings, credentials, and
conversations—is verified and preserved. The former program version is kept at
`<install-root>.previous`; `Rollback_HASHI_On_This_PC.bat` swaps versions while
carrying forward the latest user data. Any activation failure automatically
restores the former installation. `Update_HASHI_On_This_PC.bat` requires an
existing installation and never silently creates a new identity.

The build fails closed if the result exceeds 957,000,000 bytes or if a CLI
Engine adaptor/package manager is present. Every downloaded asset is pinned by
SHA-256, Python dependencies are hash locked, and `SHA256SUMS.txt` covers the
fresh image. Because `data` is intentionally mutable after publication, the PC
installer uses static manifest hashes for non-data files and live source/dest
hash comparison for `data`. Capacity is checked conservatively using 32 KiB
allocation units; NTFS with its default 4 KiB allocation unit is recommended.

Only Git-tracked files from the explicit source allowlist enter `app/hashi`.
The allowlist includes `__main__.py`, `runtime-entry.json`, `pyproject.toml`,
the standard dependency lock named by `[tool.hashi.runtime]`, and every
protected Core source required to recompute the runtime fingerprint.
It also includes `hal/`, because Function generation hard-requires the
`hal.service` entrypoint; without it the build stops at the sealing step.

Development test payloads never ship. Any nested `tests`/`test` directory and
any `windows_test_*.py` helper (the Windows permission probes under
`scripts/permissions/`) is excluded by rule, and the finished image fails
validation if one of them is ever present again. Test-only payloads inside the
pinned NumPy and SymPy distributions are pruned after dependency installation,
in the Functions runtime and in each media runtime, to stay inside the 957 MB
budget; their public modules (`numpy.testing`, `sympy.testing`) are left
untouched, and the bundled runtime-contract, Function-contract and media probe
checks run afterwards. Other pinned wheels keep their own test modules; that
third-party content is not part of the HASHI source contract. The
Function qualification/execution profile in `runtime-entry.json` is copied
byte-for-byte and is a required runtime-contract input. The bundled Python
executes both the shared runtime-contract checker and the shared Function
contract after dependencies are installed and before the image can be
published. The adapter registry must still cover the complete shared backend
catalogue, while the Function contract resolves only adapter modules physically
present in the selected distribution. A full source checkout therefore checks
every adapter; this intentionally pruned HER-only image checks every adapter it
ships without requiring excluded CLI Engines.
Untracked development state, logs, local secrets, project-private workflows,
instance-local Skills, and generated workflow runs cannot leak into a newly
built image. The tracked HASHI input must be clean, and its revision is checked
again before publication.

## Release acceptance

A successful build is not a released bundle. Before an image leaves the
building machine it still needs one end-to-end acceptance on a **clean Windows
PC with an administrator account**, using the exact image being shipped:

1. Copy the image to the USB media and double-click
   `Install_HASHI_On_This_PC.bat`; approve UAC, confirm the ownership marker,
   the local copy under `C:\HASHI-Portable\`, the shortcuts, and that a
   privately finalized image's built-in API key is already active.
2. Launch `Start_HASHI_TUI.bat` from the installed copy and send one chat turn
   that reaches the provider.
3. Optionally run `Stop_HASHI.bat`, `Diagnose_HASHI.bat` and one update to prove
   rollback and preservation of the local `data` tree.

This step cannot be replaced by a local build, a unit test, or a CI job: it is
the only check that covers UAC, the real permission profile, the local
endpoints and the packaged launcher chain together. Record the image's
`BUILD_INFO.json` revision, tree and `final_image_bytes` with the result.
