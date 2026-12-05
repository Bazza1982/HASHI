# `/hashibackup` - one instance, one package, one restore

Replacing a machine, rebuilding an instance or moving to a newer HASHI used to
mean hand-picking Agent settings and memory files, hoping nothing was missed and
having no way to prove the result. `/hashibackup` answers that with one ZIP per
instance and a transactional restore with receipts for cases that need
manual recovery.

```
/hashibackup                       menu: what would be packed, and buttons
/hashibackup plain                 pack without a password
/hashibackup pswd <password>       pack with a password (also: password)
/hashibackup list                  packages this instance holds
/hashibackup restore <name|3> [pswd <password>]
```

The menu button *Pack with a password* asks for the password where each surface
can keep it local: an inline text field on the Workbench menu, a forced reply on
Telegram whose message is deleted the moment it is read. A password typed on the
command line is accepted (that is the documented syntax) but the invoking
Telegram message is deleted and `/hashibackup` arguments are redacted in the
slash-command audit, like `/remote token`.

## What travels, and what cannot

| Carried | Why |
| --- | --- |
| `agent.md` | persona, HCC entry, standing instructions |
| the Agent's record from `agents.json` | engine, model, effort, tools, access scope, backend opt-ins |
| `bridge_memory.sqlite`, `memory_index.sqlite` | memory and its index |
| `memory/memory_plus_*.{json,md}` and `memory/memory_plus_wiki/**` | Memory+ state, notes and the promoted archive |
| `habits/*.json` | the Agent's own learned preferences |

The scope is an **allowlist** (`hashibackup.AGENT_FILES` plus those two
prefixes), not a blocklist, so a workspace cannot leak into a package by
growing a new file. Conversations, transcripts, token and tool ledgers, backend
state, scratch files, screenshots, Workbench and Agent Presence data, `.venv`,
`node_modules` and model weights are all outside it.

Credentials are never carried: `secrets.json` is not read at all, and an Agent
record field that holds a *value* (`token`, `api_key`, `password`, ...) is
dropped. Fields that hold a *name* (`telegram_token_key`,
`api_key_secret`) stay, because a restore that forgets the reference silently
unhooks a channel.

`bridge_memory.sqlite` and `memory_index.sqlite` are copied through SQLite's own
backup API, not by reading the file's bytes. Bridge Memory runs in WAL mode, so
the database file alone is only the last checkpoint: rows committed while the
Agent is running still live in `-wal`, and reading the file would silently
package an older memory.

`manifest.json` inside the package lists every Agent's settings, every file with
its size and SHA-256, what was skipped and why, and the HASHI version that wrote
it. A record never carries the source machine's `workspace_dir`; where the copy
lives is decided by the restore.

## The container

Members are deflate-compressed and written by
`orchestrator/hashibackup_zip.py`, because the standard library can read an
encrypted ZIP but cannot write one and the project does not take dependencies.

A password uses **traditional PKZIP encryption (ZipCrypto)**. That choice is
deliberate and its limits are real:

* every common tool opens it - 7-Zip, WinRAR, Info-ZIP, Windows Explorer;
  a WinZip-AES member would be unreadable to several of them, including the
  Explorer a person is most likely to have;
* it keeps the package out of casual hands and out of plain sight (the members
  are not readable as text);
* it is **not** strong cryptography. With known plaintext an attacker can
  recover the keystream. Packages carry no credentials and no code, so what a
  password protects here is personal memory, not keys.

Plain packages are verified by .NET's `Expand-Archive` in the test suite;
encrypted ones by CPython's own decryptor and by 7-Zip. A `zipfile` read without
the password raises `RuntimeError`, and with a wrong one, `Bad password`.

## Restoring

`/hashibackup restore <package>` stages and checks the entire restore before
publishing the merged Agent configuration:

1. the manifest is read and validated (format, version, per-file checksums);
2. every target file that already exists is snapshotted;
3. each file is written to a temporary name beside its target and renamed into
   place;
4. only then are the Agent records merged into `agents.json` through the same
   revision-checked publisher the rest of HASHI uses;
5. on failure before publication, HASHI attempts to put back snapshotted
   files and remove what this restore created; it does not publish the new
   configuration. A concurrent write, failed rollback or durability warning
   is reported explicitly, as described below.

Consequences worth knowing before pressing the button:

* an Agent whose memory database is open **cannot** be replaced - Windows
  refuses the rename, and the command reports which file is in use and changes
  nothing. Stop that Agent (or the instance) and run it again;
* restoring replaces an Agent's memory with the package's copy. It is not a
  merge of memory: a memory file this instance has and the package does not
  carry (a Memory+ index or wiki entry written after the backup, a habit record)
  is moved **out** of the workspace - never deleted - into
  `backups/hashibackup/replaced-*`, so what the Agent remembers is exactly the
  package's copy and the old files are still there to look at. Runtime artefacts
  outside the package scope (locks, diagnostics) are left alone;
* "the package does not carry this file" and "the package could not carry it"
  are different facts. A package records what it had to leave behind in
  `manifest.skipped` (`too_large`, `package_full`, `unreadable:*`, or a folder
  that hit the habit/wiki budget). Those paths are **not** treated as stale
  memory: the instance's own copy is the only one that still exists, so it stays
  where the Agent reads it and the receipt names how many files were left in
  place and why;
* when the package records `workspace_missing`, the restore merges the Agent's
  settings and keeps its current workspace path, including a custom directory.
  Its existing memory stays available at that path, which stays reserved for
  that Agent. The receipt explains why the package supplied no workspace files;
* the *configuration* merge is a merge: package settings win, but a field only
  this machine has (a local credential, a local flag) survives, and a save that
  lands while the restore runs keeps its own writes instead of being overwritten
  by a copy read minutes earlier;
* when workspace files are restored, the record's `workspace_dir` points to the
  local landing directory, by default `workspaces/<name>`. New Agent records
  also receive a local workspace path;
* landing folders are decided **before** the first write, and they are unique: two
  Agents whose custom directories happen to end in the same folder name get
  `memory-home` and `memory-home-2` in the package, and an Agent being restored
  never takes over a folder this instance already gave to a *different* Agent -
  the receipt names the folder and the Agent that owns it;
* the plan is checked again against `agents.json` at the moment it is published,
  under the same revision guard as the merge. A save that lands while the restore
  runs and hands a planned folder to another Agent is refused with
  `hashibackup_restore_conflict`: the restore stops, puts back the files it wrote
  (a file somebody else overwrote in the meantime is left as it is and named),
  and nothing is published, so neither Agent ends up reading the other's memory;
* the configuration merge is deep: a nested object only this machine had keeps
  its keys while the package's keys win, so a restore cannot flatten a local
  `extra` block;
* a publish that succeeded but whose directory could not be flushed is reported
  as `hashibackup_restore_durability`, **not** rolled back: `agents.json` on disk
  is the merged one, and rewriting the snapshot taken when the restore began
  would delete every save that landed since. The restored files stay to match the
  published configuration and the copies of what was replaced are kept under
  `backups/hashibackup/.restore-*`;
* if a file that was already replaced cannot be put back - another process keeps
  holding it open - the command does **not** claim it rolled back. It names the
  files that are still restored and keeps the copies of what it replaced under
  `backups/hashibackup/.restore-*`, so nothing is lost and the state is stated
  honestly;
* the memory taken out of the workspace is not slammed back over a file the Agent
  wrote again while the restore was running. That path keeps the Agent's newer
  copy, the older copy stays under `backups/hashibackup/replaced-*`, and the
  receipt names the path as not put back. The move back is a *single* atomic
  operation that refuses to replace an existing file (`os.link`, falling back to
  an exclusive create), so a save that lands between "is it there?" and "put it
  back" cannot be overwritten either.

Restart the instance, or `/reboot` the Agent, afterwards: the restore writes
files, and the running runtime already has the previous memory open.

Paths inside a package are checked twice before anything is written - they must
be in scope, and they must resolve inside the Agent's workspace - so a tampered
manifest cannot drop a file somewhere else on the machine.

## Version compatibility

`format_version` is 1. A package from a **newer** format is refused with a clear
message instead of being half-read. A package written by a **different HASHI
version** is restored as it is, with a note in the receipt, because settings and
SQLite memory keep working across releases; the receipt names both versions so
the person can judge.

The package stores the instance id it came from and never overwrites the
target's own identity, ports or credentials.

## Limits

Per file 256 MB, 1 GB and 20 000 files per package, 2000 habits and 5000 wiki
files per Agent; anything larger is skipped and listed in the receipt. Packages
land in `<bridge_home>/backups/hashibackup/` and are also sent as a document on
Telegram when the requesting surface is Telegram.
