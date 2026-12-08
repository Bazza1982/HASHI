# HASHI Tool Catalog

Full reference for all tools available to HASHI agents via function calling.
To use a tool, call it directly as a function — do not simulate or describe what you would do.

## Availability contract

The catalogue is a request-time view, not a promise that every installed tool
is executable forever. PAO intersects an Agent's permission with the current
instance's live Capability Broker registrations, supported actions and lease
expiry. Browser and computer-control tools are omitted when the matching Worker
is absent, expired, on another instance, or does not support the action. A
Worker heartbeat, expiry, disconnect or recovery updates that shared fact for
PCM, HERV3 and direct Engine consumers; they must not keep a separate list.

Execution checks the same fact again. If a Worker disappears after a model has
selected a tool, the call returns the typed `capability_unavailable` result with
a reason and next step; it is not an unexpected tool failure and should not be
blindly retried. Use `web_fetch` for ordinary public documents. Browser tools
remain necessary for JavaScript rendering, authenticated state, or interaction,
and appear only while a suitable Browser Worker is live.

## Core Tools

### bash
Execute shell commands on the host Windows 11 machine.
| Param | Required | Description |
|-------|----------|-------------|
| `command` | Yes | Shell command to execute |
| `timeout` | No | Optional timeout in seconds for this invocation only; omission means no time limit |

### file_read
Read a file's contents.
| Param | Required | Description |
|-------|----------|-------------|
| `path` | Yes | File path (absolute or relative to workspace) |
| `offset` | No | Start line number |
| `limit` | No | Max lines to return |

### file_write
Write or create a file.
| Param | Required | Description |
|-------|----------|-------------|
| `path` | Yes | File path |
| `content` | Yes | Content to write |
| `mode` | No | `"write"` (default, overwrite) or `"append"` |

### file_list
List files and directories.
| Param | Required | Description |
|-------|----------|-------------|
| `path` | Yes | Directory path |
| `recursive` | No | Boolean, recurse into subdirectories |
| `pattern` | No | Glob filter (e.g. `"*.py"`) |

## System Tools

### apply_patch
Apply a unified diff patch to a file. A rejected dry run leaves the file
unchanged. Uniform CRLF files use the strict in-process adapter, selected
before native tools, to preserve Windows line endings. LF files use native
patch when available (binary mode on Windows); diff separators are normalized
to LF. Mixed target line endings are never normalized. Native rejections remain
authoritative and do not fall through to another adapter. Context mismatches
are rejected without writing the target.

### process_list
List running processes with PID, name, CPU%, MEM%.
| Param | Required | Description |
|-------|----------|-------------|
| `filter` | No | Filter by process name substring |
| `limit` | No | Max results (default 30) |

### process_kill
Terminate a process by PID.
| Param | Required | Description |
|-------|----------|-------------|
| `pid` | Yes | Process ID |
| `signal` | No | Signal number (default 15/SIGTERM, use 9 for force kill) |

## Web & Network Tools

### web_search
Search the web via Brave Search API.
| Param | Required | Description |
|-------|----------|-------------|
| `query` | Yes | Search query |
| `count` | No | Max results to return |

### web_fetch
Fetch a URL and return its content.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | URL to fetch |

### http_request
Make an HTTP request with full control.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Request URL |
| `method` | No | GET/POST/PUT/DELETE/PATCH (default GET) |
| `headers` | No | Object of HTTP headers |
| `body` | No | Request body string |
| `timeout` | No | Timeout in seconds |

## Communication Tools

### telegram_send
Send an explicitly requested additional Telegram notification or agent-to-agent
message. If `CURRENT MESSAGE CONTEXT.output_destination` already lists Telegram
and `automatic=true`, reply normally; do not duplicate the current response with
this tool.
| Param | Required | Description |
|-------|----------|-------------|
| `text` | Yes | Message text |
| `chat_id` | No | Target chat ID |
| `agent_id` | No | Target agent name (resolves chat ID automatically) |

### Cross-agent chat (hchat)
Not a function tool — use via bash:
```
python tools/hchat_send.py --to <agent_name> --from <your_name> --text "message"
```

## Browser Tools

When a Browser Worker is live, browser tools can attach to the user's Chrome
through its authorized bridge or use its configured isolated browser. Endpoint
selection comes from the capability registration; catalogue examples do not
grant access to a browser or another HASHI instance.

### Compact browser surface (default)

A small local model gets three entry points instead of the 21 concrete tools:
`browser_read` (`what`: text | html | screenshot), `browser_act`
(`action`: click | fill | type | scroll | key | wait | select | hover) and
`browser_eval` (one JavaScript expression). Each call is expanded to the
concrete `browser_*` tool *before* the registry admits it, so permission,
capability availability, audit and dispatch keep operating on the real action.
The 21 original tools below stay allowed and stay discoverable with
`tool_find`; existing skills and prompts that name them keep working. The
measured pack payload is ~3.7k characters (~900 tokens) against ~36k
characters (~9k tokens) for the full surface.

### Route binding (`/browser 1` and `/browser 4`)

The route is a runtime fact of the turn (`request_source` is
`browser:headless` or `browser:extension`), so the model does not pass
connection parameters:

- `/browser 1` (headless): `cdp_url`, `headed`, `browser_target`,
  `handoff_id` and `tab_id` are neither offered in the schemas nor honoured
  at execution. The route is also honoured by capability discovery and by
  dispatch: a registered browser Worker (provider `extension` or `embedded`)
  and the CLI browser gateway both speak for the user's logged-in browser, so
  route 1 reaches neither of them and the standalone executor never
  auto-discovers a CDP endpoint nor falls back to the extension bridge. When
  the standalone executor (Playwright) is not installed the route reports
  `headless_executor_not_installed` and refuses; it never borrows a session.
  The route also narrows *which* actions exist: `browser_type_text`,
  `browser_react`, `browser_active_tab`, `browser_get_media_state`,
  `browser_play` and `browser_open_play_verify` are extension contracts
  (`headless_action_unsupported`), so they are absent from the schemas, from
  `tool_find` and from admission on route 1, and `browser_act` offers
  click | fill | scroll | key | wait | select | hover there — in the enum and
  in the help text alike, so the sentence a small model reads never names an
  action the route cannot run. Refusal happens
  before execution, which matters for the media-verification tool: it probes
  the extension and may launch a desktop browser, so route 1 must answer
  first.
- `/browser 4` (extension bridge): when exactly one browser is connected it is
  selected automatically; an explicit `browser_target` (Chrome/Edge) is
  advertised in the `browser_read`/`browser_act`/`browser_eval` schemas and
  kept. With several connected, nothing is invented and the Worker keeps its
  own default selection. This route is the logged-in *extension* only: the
  embedded desktop provider is a different transport, so it is excluded from
  the advertised choices, from the automatic single-browser selection, from
  capability availability (`extension_bridge_not_connected`) and from
  dispatch, which states `provider=extension` instead of relying on a
  browser name that both providers could share. That stated transport
  outranks the model's `browser_target` at every entry: the target only
  chooses among browsers registered under it, and a target that names the
  other transport (`embedded`) is refused
  (`browser_target_conflicts_with_route`) rather than moving the call.
- `/browser 3` (Brave `web_search` + `web_fetch`) is unchanged.

The route is read when each model payload is assembled, not when the tool view
is constructed: an on-demand view installed once and reused across turns still
pre-attaches the compact tools on a `/browser` turn, and the per-request audit
context written to that view reaches the wrapped registry so schema, argument
binding and availability always describe the same turn.

### browser_session
Execute a multi-step browser workflow on a single page. Most powerful browser tool.
| Param | Required | Description |
|-------|----------|-------------|
| `steps` | Yes | Array of action objects (see actions below) |
| `url` | No | Initial URL to navigate to |
| `cdp_url` | No | Chrome DevTools Protocol URL |
| `headed` | No | Boolean, show browser window |

**Step actions:** `goto`, `click`, `fill`, `submit`, `key`, `scroll`, `scroll_to`, `hover`, `select`, `wait_for`, `screenshot`, `get_text`, `evaluate`, `wait`, `back`, `forward`, `reload`.

Example steps:
```json
[
  {"action": "goto", "url": "https://example.com"},
  {"action": "click", "selector": "#btn"},
  {"action": "fill", "selector": "#q", "text": "hello"},
  {"action": "screenshot"}
]
```

### browser_screenshot
Take a screenshot of a page.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `full_page` | No | Capture full page (bool) |
| `wait_ms` | No | Wait before screenshot |
| `cdp_url` | No | CDP URL |
| `headed` | No | Show browser window |

### browser_get_text
Get visible text from a JS-rendered page.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `max_length` | No | Max characters to return |
| `wait_ms` | No | Wait for rendering |
| `cdp_url` | No | CDP URL |

### browser_get_html
Get fully rendered HTML after JS execution.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `max_length` | No | Max characters to return |
| `wait_ms` | No | Wait for rendering |
| `cdp_url` | No | CDP URL |

### browser_click
Click an element by CSS selector.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector |
| `cdp_url` | No | CDP URL |

### browser_react
Apply and verify a Like reaction on one uniquely identified feed post. Prefer this over generic JavaScript clicks for LinkedIn.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Feed URL |
| `post_text` | Yes | Distinctive visible excerpt from the target post |
| `author` | No | Visible author name used to disambiguate |
| `reaction` | No | Currently `like` |
| `wait_ms` | No | Wait for UI state verification |

### browser_fill
Fill a form field, optionally submit.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector for input |
| `text` | Yes | Text to fill |
| `submit` | No | Press Enter after filling (bool) |
| `cdp_url` | No | CDP URL |

### browser_evaluate
Execute JavaScript on a page.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `script` | Yes | JavaScript to execute |
| `wait_ms` | No | Wait before executing |
| `cdp_url` | No | CDP URL |

### browser_scroll
Scroll a page by pixels or to an element. The extension path automatically falls back to the largest visible internal scroll container when the window itself does not move.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `x` | No | Horizontal scroll pixels |
| `y` | No | Vertical scroll pixels |
| `selector` | No | Scroll element into view |
| `cdp_url` | No | CDP URL |

### browser_hover
Hover over an element.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector |
| `cdp_url` | No | CDP URL |

### browser_key
Press keyboard keys.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `key` | Yes | Key to press (e.g. "Enter", "Control+a") |
| `selector` | No | Focus element first |
| `cdp_url` | No | CDP URL |

### browser_select
Select from a dropdown.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector for select element |
| `value` | No | Option value |
| `label` | No | Option label text |
| `index` | No | Option index |
| `cdp_url` | No | CDP URL |

### browser_wait_for
Wait for a CSS selector to appear.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector to wait for |
| `timeout_ms` | No | Max wait time in ms |
| `cdp_url` | No | CDP URL |

### browser_get_attribute
Get an HTML attribute value from an element.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector |
| `attribute` | Yes | Attribute name |
| `cdp_url` | No | CDP URL |

### browser_drag
Drag and drop between elements.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `source` | Yes | Source CSS selector |
| `target` | Yes | Target CSS selector |
| `cdp_url` | No | CDP URL |

### browser_upload
Upload a file via file input.
| Param | Required | Description |
|-------|----------|-------------|
| `url` | Yes | Page URL |
| `selector` | Yes | CSS selector for file input |
| `file_path` | Yes | Local file path to upload |
| `cdp_url` | No | CDP URL |
