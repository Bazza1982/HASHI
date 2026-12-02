"""Native /batch command: submit, inspect and read HERV3 async batches.

The command is a thin renderer over :mod:`orchestrator.batch_entry`, which in
turn uses the asynchronous path merged in PR #307.  It adds no second job
store, no second credential path and no second provider client.
"""

from __future__ import annotations

import html

from orchestrator import ui_language
from orchestrator.batch_entry import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_QUEUED,
    STATE_RUNNING,
    BatchEntryError,
    BatchEntryService,
    BatchResultPayload,
    catalogue,
    is_partial,
    result_error,
    result_text,
    user_state,
)
from orchestrator.command_registry import RuntimeCommand
from orchestrator.command_ui import card_title

RESERVED_SUBCOMMANDS = {
    "submit",
    "status",
    "results",
    "result",
    "retry",
    "list",
    "ls",
    "models",
    "help",
    "-h",
    "--help",
}

#: How many jobs the bare /batch dashboard lists.
DASHBOARD_JOBS = 8
#: Telegram caps one message at 4096 characters; split well below it so a long
#: result set arrives complete instead of being trimmed to a preview.
REPLY_CHUNK = 3500
#: How much result text one command delivers.  A longer answer is not trimmed:
#: it is split into parts the same person can page through with
#: ``/batch results <job> --part N``, which re-checks the job's ownership every
#: time.  Pointing at a saved file instead was wrong: the record lives in the
#: instance's shared state directory, which /getfile refuses to read.
RESULT_DELIVERY_MAX = 100_000
#: Default and maximum size of /batch list.
LIST_DEFAULT = 10
LIST_MAX = 30

_MODEL_FLAGS = {"--model", "-m"}
_EFFORT_FLAGS = {"--effort", "-e"}
_PART_FLAGS = {"--part", "-p"}

TITLE_JOBS = "Batch jobs"
TITLE_MODELS = "Batch models"
TITLE_JOB = "Batch job"
TITLE_RESULTS = "Batch results"


def tr(key: str, **values) -> str:
    return ui_language.tr("batch." + key, **values)


def _message_text(update) -> str:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    return str(getattr(message, "text", "") or "")


def _raw_after(update, args) -> str:
    """Typed text wins; a programmatic caller may only supply parsed args."""

    text = _message_text(update).strip()
    if text.startswith("/"):
        head, _sep, tail = text.partition(" ")
        if head.split("@", 1)[0].lower() == "/batch":
            return tail.strip() or " ".join(args or []).strip()
    return " ".join(args or []).strip()


def _split(raw: str) -> tuple[str, str]:
    if not raw:
        return "dashboard", ""
    head, _sep, rest = raw.partition(" ")
    word = head.strip().lower()
    if word in RESERVED_SUBCOMMANDS:
        if word in {"-h", "--help"}:
            return "help", ""
        if word == "ls":
            word = "list"
        if word == "result":
            word = "results"
        return word, rest.strip()
    return "dashboard", ""


def _take_value(tail: str) -> tuple[str | None, str]:
    text = tail.strip()
    if not text:
        return None, ""
    head, _sep, rest = text.partition(" ")
    return head.strip(), rest.strip()


def _flags(raw: str) -> tuple[dict[str, str], str]:
    """Take leading ``--model`` / ``--effort`` flags off a submit line.

    Only flags ahead of the prompt are parsed, so a prompt that happens to
    start with a dash after the first word is never silently eaten.
    """

    options: dict[str, str] = {}
    rest = raw.strip()
    while rest.startswith("-"):
        head, _sep, _tail = rest.partition(" ")
        word = head.strip()
        if word in _MODEL_FLAGS:
            value, rest = _take_value(_tail)
            if value is None:
                raise BatchEntryError("invalid_flags", word)
            options["model"] = value
        elif word in _EFFORT_FLAGS:
            value, rest = _take_value(_tail)
            if value is None:
                raise BatchEntryError("invalid_flags", word)
            options["effort"] = value
        else:
            break
        rest = rest.strip()
    return options, rest


def _job_and_page(rest: str) -> tuple[str, int]:
    """Split ``<job id> [--part N]``.

    The page number belongs to the delivery, not to the job: an answer longer
    than one message is read back in parts by the same person, and every part
    runs the same ownership check as the first.
    """

    words = str(rest or "").split()
    token: list[str] = []
    page = 1
    index = 0
    while index < len(words):
        word = words[index]
        if word in _PART_FLAGS:
            index += 1
            if index >= len(words):
                raise BatchEntryError("invalid_flags", word)
            try:
                page = int(words[index])
            except ValueError:
                raise BatchEntryError("invalid_flags", word) from None
            if page < 1:
                raise BatchEntryError("invalid_flags", word)
            index += 1
            continue
        token.append(word)
        index += 1
    return " ".join(token).strip(), page


#: Surfaces whose transport address really is a party boundary.
_TRANSPORT_SURFACES = {"telegram", "whatsapp"}


def _caller(update) -> str:
    """The party this command speaks for, from the trusted Session attribution.

    The authenticated command bridge binds every command to a Session
    (``_hashi_session_id``) and, when it has one, to an authenticated owner
    (``_hashi_owner_id``).  That pair is the party boundary here, because
    Workbench hands every Session of an instance to the same configured actor
    and generates the transport chat id: two sessions differ, their chat ids do
    not.  On a chat surface the chat id remains the boundary, which is exactly
    what it always meant.

    Anything else is unattributable and returns "" and the service then refuses
    the read or the write instead of scoping it to a guess.
    """

    session_id = str(getattr(update, "_hashi_session_id", None) or "").strip()
    owner_id = str(getattr(update, "_hashi_owner_id", None) or "").strip()
    if session_id:
        return f"session:{owner_id or '-'}:{session_id}"
    if owner_id:
        return f"owner:{owner_id}"
    surface = (
        str(getattr(update, "_hashi_session_surface", None) or "telegram")
        .strip()
        .lower()
    )
    if surface in _TRANSPORT_SURFACES:
        chat = getattr(update, "effective_chat", None) or getattr(update, "chat", None)
        chat_id = getattr(chat, "id", None)
        return "" if chat_id is None else f"chat:{chat_id}"
    return ""


def _chunks(text: str, limit: int) -> list[str]:
    """Split on line boundaries so every chunk carries whole HTML fragments."""

    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append("".join(current))
                current = []
                size = 0
            chunks.append(line[:limit])
            line = line[limit:]
        if current and size + len(line) > limit:
            chunks.append("".join(current))
            current = []
            size = 0
        current.append(line)
        size += len(line)
    if current:
        chunks.append("".join(current))
    return chunks or [text]


async def _send_long(
    runtime,
    update,
    text: str,
    *,
    job_id: str = "",
    page: int = 1,
    notices: str = "",
) -> None:
    """Deliver one part of the answer, in as many messages as it needs.

    A result longer than ``RESULT_DELIVERY_MAX`` is not trimmed to a preview and
    not pointed at a file: the head is delivered in full and the receipt says
    exactly how to read the next part, ``/batch results <job> --part N``.  That
    route re-checks who is asking, which a saved path could not do — the record
    sits in the instance's shared state directory, outside what /getfile may
    open for this Agent.

    ``text`` is the stable answer only: it is sliced by absolute offset, so
    anything that can differ between two reads of the same finished job (a
    refresh warning, a save failure this invocation happened to hit) is sent as
    ``notices``, in its own message.  Folding those lines into the paged text
    shifted every page boundary and silently skipped characters.
    """

    if notices:
        await _send(runtime, update, notices)
    start, end, pages, current = _page_span(text, page)
    chunks = _chunks(text[start:end], REPLY_CHUNK)
    total = len(chunks)
    for index, chunk in enumerate(chunks, 1):
        header = "" if total == 1 else tr("results.part", index=str(index), total=str(total)) + "\n"
        await _send(runtime, update, header + chunk)
    if end < len(text):
        await _send(
            runtime,
            update,
            _overflow_receipt(
                job_id, page=current, pages=pages, remaining=len(text) - end
            ),
        )


def _page_span(text: str, page: int) -> tuple[int, int, int, int]:
    """The slice of ``text`` this invocation delivers, and which part it is.

    Parts are fixed windows, so nothing is lost between them.  A page number past
    the end is clamped: the caller is told which part it actually got, instead of
    being handed a different part without knowing.
    """

    pages = max(1, (len(text) + RESULT_DELIVERY_MAX - 1) // RESULT_DELIVERY_MAX)
    current = min(max(1, int(page)), pages)
    start = (current - 1) * RESULT_DELIVERY_MAX
    return start, min(len(text), start + RESULT_DELIVERY_MAX), pages, current


def _overflow_receipt(job_id: str, *, page: int, pages: int, remaining: int) -> str:
    """How to read the rest, in a form that actually works.

    The old receipt named the saved record and told the reader to fetch it with
    /getfile.  That path is in the instance's shared state directory, which
    /getfile refuses for this Agent, so the tail was lost even though the file
    existed.  Paging is the route that is reachable from the same conversation
    that asked for the job, and it re-checks the job's ownership every time.
    """

    current = min(max(1, int(page)), max(1, int(pages)))
    return tr(
        "results.overflow_part",
        remaining=str(remaining),
        page=str(current),
        total=str(int(pages)),
        command=html.escape(f"/batch results {job_id} --part {current + 1}"),
    )


async def _send(runtime, update, text: str) -> None:
    if hasattr(runtime, "_reply_text"):
        await runtime._reply_text(update, text, parse_mode="HTML")
        return
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is not None and hasattr(message, "reply_text"):
        await message.reply_text(text, parse_mode="HTML")
        return
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        await runtime.send_long_message(
            chat_id, text, request_id="batch-command", purpose="command"
        )


# -- rendering ------------------------------------------------------------


def _state_label(job) -> str:
    bucket = user_state(job)
    if bucket == STATE_COMPLETED and is_partial(job):
        return tr("state.completed_partial")
    return tr(f"state.{bucket}")


def _state_icon(job) -> str:
    bucket = user_state(job)
    if bucket == STATE_QUEUED:
        return "⏳"
    if bucket == STATE_RUNNING:
        return "🔄"
    if bucket == STATE_COMPLETED:
        return "✅"
    if bucket == STATE_FAILED:
        return "❌"
    return "❔"


def _when(value) -> str:
    text = str(value or "").strip()
    return text[:19].replace("T", " ") if text else "-"


def _job_line(job) -> str:
    return tr(
        "list.line",
        state=html.escape(str(_state_label(job))),
        model=html.escape(str(job.base_model_id or "-")),
        job_id=html.escape(str(job.job_id)),
        created=html.escape(_when(job.created_at)),
    )


def _job_card(job, note: str) -> str:
    lines = [
        card_title("🧾", TITLE_JOB),
        tr("job.state", state=html.escape(str(_state_label(job)))),
        tr("job.model", model=html.escape(str(job.base_model_id or "-"))),
        tr("job.created", created=html.escape(_when(job.created_at))),
    ]
    if job.reasoning_effort:
        lines.append(tr("job.effort", effort=html.escape(str(job.reasoning_effort))))
    if job.batch_id:
        lines.append(tr("job.batch_id", batch_id=html.escape(str(job.batch_id))))
    if job.error:
        lines.append(tr("job.error", error=html.escape(str(job.error)[:500])))
    if note:
        lines.append(tr("job.note", note=html.escape(str(note)[:300])))
    return "\n".join(lines)


def _results_card(payload: BatchResultPayload) -> str:
    job = payload.job
    note = payload.note
    items = payload.items
    lines = [card_title("📄", TITLE_RESULTS)]
    lines.append(tr("job.state", state=html.escape(str(_state_label(job)))))
    if user_state(job) != STATE_COMPLETED:
        lines.append(tr("results.not_ready", state=html.escape(str(_state_label(job)))))
        if job.error:
            lines.append(tr("job.error", error=html.escape(str(job.error)[:500])))
        if note:
            lines.append(tr("job.note", note=html.escape(str(note)[:300])))
        if payload.artifact_error:
            lines.append(
                tr("results.save_failed", detail=html.escape(payload.artifact_error[:300]))
            )
        return "\n".join(lines)
    # A completed answer is the text that gets paged, so it must be the only
    # thing in it: notes and save failures vary from one read to the next, and
    # anything variable moves the page boundaries and makes the reader skip
    # characters between two parts.  They are delivered by
    # ``_results_notices`` instead, in their own message.
    if not items:
        lines.append(tr("results.none"))
    for index, item in enumerate(items, 1):
        failure = result_error(item)
        if failure:
            lines.append(
                tr("results.error_item", index=index, error=html.escape(failure[:300]))
            )
            continue
        text = result_text(item)
        lines.append(tr("results.item", index=index, chars=len(text)))
        if text:
            lines.append(html.escape(text))
        usage = item.get("usage") or {}
        if isinstance(usage, dict) and usage:
            parts = " · ".join(
                f"{key}={usage[key]}"
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost")
                if usage.get(key) is not None
            )
            if parts:
                lines.append(tr("results.usage", usage=html.escape(parts)))
    return "\n".join(lines)


def _results_notices(payload: BatchResultPayload) -> str:
    """The lines of one read that are not part of the answer.

    A refresh that could not reach the provider, and a record file that this
    invocation failed to write, both describe *this* read rather than the job.
    They are therefore kept out of the paged text: two reads of one finished
    job would otherwise disagree about where character 100 000 falls, and the
    part after it would start past the boundary and drop the characters in
    between.  An unfinished job keeps them inside its (short, unpaged) card.
    """

    if user_state(payload.job) != STATE_COMPLETED:
        return ""
    lines = []
    if payload.note:
        lines.append(tr("job.note", note=html.escape(str(payload.note)[:300])))
    if payload.artifact_error:
        lines.append(
            tr("results.save_failed", detail=html.escape(payload.artifact_error[:300]))
        )
    return "\n".join(lines)


def _models_card() -> str:
    lines = [card_title("🧠", TITLE_MODELS)]
    entries = catalogue()
    if not entries:
        lines.append(tr("models.empty"))
        return "\n".join(lines)
    for entry in entries:
        lines.append(
            tr(
                "models.line",
                model=html.escape(entry["batch_model_id"]),
                tiers=html.escape(", ".join(entry["reasoning_efforts"])),
                default=html.escape(str(entry["default_reasoning_effort"] or "-")),
            )
        )
    lines.extend(["", tr("models.realtime")])
    return "\n".join(lines)


def _error_text(error: BatchEntryError) -> str:
    """One refusal, rendered.  Values are escaped here, so callers do not."""

    code = error.code
    detail = str(error.detail or "")
    if code == "model_unsupported":
        model, _sep, known = detail.partition("|")
        return tr("error.model_unsupported", model=html.escape(model), known=html.escape(known))
    if code == "not_retryable":
        job_id, _sep, state = detail.partition("|")
        return tr("error.not_retryable", job_id=html.escape(job_id), state=html.escape(state))
    if code in {"not_found", "ambiguous"}:
        return tr(f"error.{code}", job_id=html.escape(detail))
    if code == "invalid_flags":
        return tr("error.invalid_flags", flag=html.escape(detail))
    if code == "provider_unsupported":
        return tr("error.provider_unsupported", provider=html.escape(detail))
    if code == "provider_unavailable":
        provider, _sep, reason = detail.partition("|")
        return tr(
            "error.provider_unavailable",
            provider=html.escape(provider),
            detail=html.escape(reason),
        )
    if code == "variant_not_allowed":
        model, _sep, reason = detail.partition("|")
        return tr(
            "error.variant_not_allowed",
            model=html.escape(model),
            detail=html.escape(reason),
        )
    if code == "owner_unknown":
        return tr("error.owner_unknown", job_id=html.escape(detail))
    if code == "no_key":
        return tr("error.no_key", provider=html.escape(detail))
    if code == "effort":
        return tr("error.effort", detail=html.escape(detail))
    return tr(f"error.{code}")


# -- entry point ----------------------------------------------------------


async def batch_command(runtime, update, context) -> None:
    service = BatchEntryService(runtime, caller=_caller(update))
    raw = _raw_after(update, getattr(context, "args", None))
    action, rest = _split(raw)
    try:
        if action == "models":
            await _send(runtime, update, _models_card())
        elif action == "list":
            await _send(runtime, update, await _list(service, rest))
        elif action == "submit":
            options, prompt = _flags(rest)
            await _send(runtime, update, await _submit(service, prompt, options))
        elif action == "status":
            job, note = await service.refresh(rest)
            await _send(runtime, update, _job_card(job, note))
        elif action == "results":
            token, page = _job_and_page(rest)
            payload = await service.results(token)
            await _send_long(
                runtime,
                update,
                _results_card(payload),
                job_id=str(payload.job.job_id),
                page=page,
                notices=_results_notices(payload),
            )
        elif action == "retry":
            job, note = await service.retry(rest)
            head = tr("retried", job_id=html.escape(str(job.job_id)))
            await _send(runtime, update, head + "\n" + _job_card(job, note))
        else:
            await _send(runtime, update, await _dashboard(service))
    except BatchEntryError as error:
        await _send(runtime, update, _error_text(error))
    except Exception as error:  # noqa: BLE001 - the user must see the real reason
        detail = f"{type(error).__name__}: {error}"[:400]
        await _send(runtime, update, tr("error.service", detail=html.escape(detail)))


async def _dashboard(service: BatchEntryService) -> str:
    lines = [card_title("🗂", TITLE_JOBS), tr("scope"), "", tr("usage")]
    try:
        # Listing is a read of the local record: it needs no Provider, and it
        # shows only this caller's jobs - which requires knowing who that is.
        service.require_attribution()
        handle = service.store()
        total = service.total(handle)
        jobs = service.recent(handle, DASHBOARD_JOBS)
    except BatchEntryError as error:
        lines.extend(["", _error_text(error)])
        return "\n".join(lines)
    lines.extend(["", card_title("📚", TITLE_JOBS)])
    if not jobs:
        lines.append(tr("list.empty"))
    for job in jobs:
        lines.append(f"{_state_icon(job)} " + _job_line(job))
    if total > len(jobs):
        lines.append(tr("list.more", shown=len(jobs), total=total))
    return "\n".join(lines)


async def _list(service: BatchEntryService, rest: str) -> str:
    count = LIST_DEFAULT
    text = str(rest or "").strip()
    if text.isdigit():
        count = max(1, min(LIST_MAX, int(text)))
    lines = [card_title("📚", TITLE_JOBS)]
    try:
        service.require_attribution()
        handle = service.store()
        total = service.total(handle)
        jobs = service.recent(handle, count)
    except BatchEntryError as error:
        lines.append(_error_text(error))
        return "\n".join(lines)
    if not jobs:
        lines.append(tr("list.empty"))
        return "\n".join(lines)
    for job in jobs:
        lines.append(f"{_state_icon(job)} " + _job_line(job))
    if total > len(jobs):
        lines.append(tr("list.more", shown=len(jobs), total=total))
    return "\n".join(lines)


async def _submit(service: BatchEntryService, prompt: str, options: dict[str, str]) -> str:
    if not prompt.strip():
        return tr("error.invalid_prompt")
    job, note = await service.submit(
        prompt, model=options.get("model"), effort=options.get("effort")
    )
    key = "submitted_unconfirmed" if note else "submitted"
    lines = [
        tr(
            key,
            job_id=html.escape(str(job.job_id)),
            model=html.escape(str(job.base_model_id or "-")),
            state=html.escape(str(_state_label(job))),
        )
    ]
    if note:
        lines.append(tr("unconfirmed_hint"))
    if job.error:
        lines.append(tr("job.error", error=html.escape(str(job.error)[:500])))
    lines.append(tr("submit_hint", job_id=html.escape(str(job.job_id))))
    return "\n".join(lines)


def get_commands():
    return [
        RuntimeCommand(
            "batch",
            "Submit and read asynchronous batch jobs",
            batch_command,
        )
    ]


def get_callbacks():
    return []


__all__ = ["batch_command", "get_callbacks", "get_commands"]
# HASHI-Fingerprint: hfp_a7b8fdd17468425398da732e43116ed4
