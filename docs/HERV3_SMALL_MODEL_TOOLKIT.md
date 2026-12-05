# HERV3 Small-Model Daily & Developer Toolkit

Status: **experimental branch; local validation and PR review required**.
Functional owner: **PAO Tool Registry** (capability/admission/execution); HERV3 Provider
only projects compact tool definitions. Engineering placement: **Layer 2 Functions**.
No protected Core, production process, Remote or instance config changes.

## Why

Qwen/Gemma-class models work more reliably with small, structured, higher-level
operations instead of generating large PowerShell/Python commands. The existing
large tool catalogue remains available but need not be sent with every prompt.

| Tool | Purpose |
|---|---|
| `tool_find` | Find and reveal existing allowed tools, e.g. `{"pack":"office_basic"}` |
| `project_locate` | Locate SOK/other projects by name or Git remote, within a known Workzone root |
| `code_search` | Fast ripgrep source search with partial results and a tool-local deadline |
| `git_inspect` | Read status, branches, log, diff stat and sanitised remotes |
| `file_manage` | Create directory, copy or move with explicit overwrite behaviour |
| `text_replace` | Exact-count UTF-8 text replacement, preview optional |
| `data_inspect` | Structured CSV, TSV, JSON, JSONL preview |

Existing `file_search`, `log_query`, `shell`, `apply_patch`,
`workspace_inspect`, `verification_run`, Office, Browser and all configured
tools remain available. The toolkit does not replace the separate scoped-search
repair under development.

## Tool-local timeout, no Agent timeout

`code_search` defaults to a **15-second tool call** (parameter `timeout_s` up
to 60 seconds). On deadline, it returns `partial=true` and `stop_reason` so the
Agent can narrow scope, switch strategy or report an evidence gap. It does not
end the HERV3 Turn or cap tool loops. `project_locate` and `git_inspect` also
have individual bounded call budgets, never an overall Agent budget.

## Opt-in compact presentation

The branch preserves the original full-tool behaviour by default. For a single
**non-production** test backend row inside ignored local `agents.json`:

~~~json
{
  "tools": {
    "herv3_tool_presentation": {
      "mode": "on_demand"
    }
  }
}
~~~

This is a standard backend row `tools` setting. Global `default_tools` can
also carry this option, but **do not enable globally for initial tests**.

Instances whose allowed_tools uses the * wildcard must additionally list the
toolkit tools explicitly (for example tool_find, project_locate,
code_search, git_inspect, file_manage, text_replace, data_inspect).
A wildcard alone does not adopt the new tools, so instances without this
configuration keep their prior behaviour unchanged (the same precedent as
media_read and vision_inspect).

In HERV3 on-demand mode, the initial model payload offers a small starter set
and a few goal-matched suggestions. A `tool_find` call activates matching
already-allowed tool schemas on the next provider call. This is a
request-local presentation view, **not** a new allowlist or permission gate;
every invocation still crosses the original Tool Registry, Workzone boundaries,
availability, fingerprint checks and audit. A larger HERV3 model can opt in too.

`frontend_send_attachments` belongs to the starter set and to the `core` and
`daily` tiers, so "make a spreadsheet and send it to me" needs no discovery
step. `tool_find` also takes plain language (`workbench发送文件`,
`send file`, `xlsx`/`docx`/`pptx`/`pdf`) and ranks the specific task word above
generic words such as `file`, which otherwise matched every file tool first.

`office_create` joins the starter set for the same reason: "make me a
.docx / .xlsx / .pptx" should not start with a shell. Its first description
sentence names Word/Excel/PowerPoint output and says no shell, `pip install`
or Word/Office COM is needed. There is no `office_convert` tool: PDF output is
the `office_edit` action `office_convert`, which the description reaches through
`tool_find` (a `pdf` query returns `office_edit`). The other Office tools still
wait behind `tool_find`, and the existing Office
runtime qualification gate is untouched: without a qualified runtime no
Office schema is offered at all.

The rest of the everyday pack is starter-level too: `office_inspect` (read a
document without a shell), `web_search` / `web_fetch` (look something up),
`vision_inspect` (read an image) and `file_list` (list a directory). Each one
still crosses its own gate — no Office or vision runtime means no schema — so
the starter list only decides *presentation*, never permission. With the two
question tools hidden the pack stays at about twenty schemas.

When the question-card policy is disabled, `ask_user` and `get_user_answer`
are **not** offered at all: calling one on a disabled policy waits ~15 s and
then fails, which is a trap rather than a tool. `tool_find` drops them from its
candidate set *before* scoring and before `limit`: a search never offers them,
and a dead tool cannot consume the one slot a usable tool needed. An unknown
policy changes nothing (the registry still gates the call).

`tool_find` also understands everyday Chinese and English wording now:
`看图` / `图片` / `照片` / `截图` reach `vision_inspect`, `提醒` / `定时` /
`闹钟` / `日程` / `schedule` / `remind` reach the `hashi_scheduler_*` family
(a reminder is created by `hashi_scheduler_create`; there is no bare
`hashi_scheduler` tool), `上网` / `查资料` / `新闻` / `链接` / `url` reach
`web_search` / `web_fetch`, and `记忆` / `笔记` / `知识库` / `wiki` reach
`memory_search` / `wiki_search`.

Example:

1. `project_locate({"name":"SOK","root":"D:/Projects"})` finds candidate paths.
2. `git_inspect({"operation":"status","path":"<returned folder>"})` checks Git.
3. For Excel, `tool_find({"pack":"office_basic"})`, then call existing Office tools.
4. For a test, `tool_find({"pack":"verification"})`, then existing verification tools.

### Scope and behaviour

- Reads use frozen read Workzones; mutations use writable Workzones.
- Repository discovery does not follow symlinked directories.
- Git inspection is read-only, with credential-stripped remote output.
  Existing shell retains git commit/push; no second Git identity system.
- Exact text replacements require the expected literal occurrence count.
- Source search uses `rg` when installed, otherwise a bounded Python literal
  fallback; regex requires `rg`.
- Failures use typed JSON `ok=false`; Registry recognises these as tool errors.
- An Office `STORAGE_LIMIT` refusal names the directory whose free space was
  actually measured (the per-session `state_root` scope) together with the free space
  and required threshold, in both the summary and `data`, and still reports
  `work_root` as the output directory only — so separately mounted volumes cannot be
  confused. Never a bare message.
- No new runtime dependencies, background worker, permissions, lifecycle process
  or hard Agent ceiling.

## Local validation

See [HERV3 Toolkit Local Handover](HERV3_TOOLKIT_LOCAL_HANDOVER.md).
Test on an isolated HASHI copy and Workzones using Qwen/Gemma4 plus one large
HERV3 model; check Windows/WSL paths, Office discovery, cancellation, no
permission expansion, and unchanged protected Core. Do not merge or deploy
before Barry reviews the PR.

## Files

- `tools/developer_toolkit_schemas.py`: concise function schemas.
- `tools/developer_toolkit.py`: PAO Function implementations.
- `tools/tool_presentation.py`: per-request schema discovery view.
- `tools/registry.py`: existing admission/dispatch integration.
- `adapters/her_v2_provider.py`: opt-in HERV3 view.
- `tests/test_herv3_developer_toolkit.py`: local regression fixtures.
