"""Derived, rebuildable HERV3 Session statistics projection.

The canonical HER tables remain the only authority: ``her_provider_requests``
holds immutable Provider usage facts, ``her_provider_request_valuations`` holds
their price-versioned money, and ``her_active_turn_recovery`` plus
``her_provider_context_items`` hold the last exact Provider boundary.  This
module owns nothing canonical.  It folds those facts into three small derived
tables so status surfaces can read one row instead of rescanning a Session
history:

* ``her_session_stats`` — one aggregate row per Session;
* ``her_session_provider_stats`` — one aggregate row per Session/Provider/model;
* ``her_context_observations`` — one composition estimate per Provider request,
  taken from the exact prompt that request sent and keyed by its identity.

Why a projection instead of an index-only read
----------------------------------------------
``HerSessionStore.usage_summary()`` already exists and stays authoritative for
the full per-Turn/per-Provider detail.  It is not a cheap status read: every
call materialises every request row of the Session, joins its valuation, and
aggregates in Python.  Moving that aggregation into SQL (``GROUP BY``) removes
the Python work but still visits every matching index entry, and the money
still needs the valuation join, so the read stays proportional to the number of
Provider calls a Session has made.  A long-running Session accumulates
thousands of them.  The folded tables make the steady-state read a bounded
number of primary-key lookups instead.

Correctness rules
-----------------
* Folding happens inside the same transaction, and from the same control flow,
  that inserts the canonical request row, and only for rows the canonical
  ``INSERT OR IGNORE`` actually inserted.  A repeated receipt therefore cannot
  be counted twice, and a rolled-back write cannot leave a phantom count.
* ``unknown`` is never coerced to ``0``.  A request with no valuation keeps the
  Session cost unknown (``cost_usd`` stays ``None``) and is counted in
  ``cost_unknown_requests``; a genuine ``0.0`` local/free call is a known zero.
  Cache hit/miss tokens follow the same rule per Session counter.
* The projection is a display/telemetry view.  Automatic Compact must decide
  from the real target model and the next real Provider context, so it must
  never read this module; an observation can be stale by definition of
  "latest observed".
* A measurement and a composition describe one prompt only when both name the
  same Provider request.  The pairing is that identity, never the newest
  boundary of a Turn: the newest boundary usually belongs to the next request.
  When no composition names the measured request, the total is still reported
  and the split stays unavailable rather than being borrowed.
* ``rebuild_session_stats()`` recomputes everything from the canonical tables
  and must reproduce the incrementally folded values exactly.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

PROJECTION_VERSION = 1
CONTEXT_OCCUPANCY_FORMAT = "herv3-context-occupancy-v1"
COMPONENT_SOURCE = "estimate-of-sent-boundary"

#: Numeric Session/Provider counters shared by both folded tables.
COUNTER_FIELDS: tuple[str, ...] = (
    "provider_requests",
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
    "cache_observed_requests",
    "cache_unknown_requests",
    "cost_known_requests",
    "cost_unknown_requests",
    "compact_requests",
    "retry_count",
)

_SYSTEM_ROLES = frozenset({"system", "developer"})


def empty_totals() -> dict[str, Any]:
    """Return a zeroed counter block with ``unknown`` cost preserved."""

    totals: dict[str, Any] = {field: 0 for field in COUNTER_FIELDS}
    totals["cost_usd"] = None
    totals["pricing_revisions"] = []
    return totals


def totals_from_row(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Read one folded counters row into the public totals shape."""

    if row is None:
        return empty_totals()
    totals: dict[str, Any] = {
        field: int(row[field] or 0) for field in COUNTER_FIELDS
    }
    cost = row["cost_usd"]
    totals["cost_usd"] = None if cost is None else round(float(cost), 6)
    totals["pricing_revisions"] = _string_list(row["pricing_revisions_json"])
    return totals


def _string_list(value: Any) -> list[str]:
    try:
        parsed = json.loads(str(value or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return sorted({str(item) for item in parsed if str(item)})


def estimate_tokens(text: str) -> int:
    """Use HASHI's shared conservative estimator with a local fallback."""

    try:
        from tools.token_tracker import estimate_tokens as shared_estimator

        return int(shared_estimator(text))
    except Exception:
        value = str(text or "")
        return max(1, (len(value.encode("utf-8")) + 2) // 3) if value else 0


def estimate_message_tokens(
    encoded_messages: Sequence[str],
) -> dict[str, int]:
    """Estimate the system/message split of one exact Provider boundary.

    ``encoded_messages`` are the stored JSON encodings of the messages that
    were actually sent, so the same sequence can be replayed later to rebuild
    this estimate.  Tool schemas and the Provider envelope are not part of this
    number; the caller derives them as the remainder of the measured prompt.
    """

    system_tokens = 0
    message_tokens = 0
    for encoded in encoded_messages:
        raw = str(encoded or "")
        if not raw:
            continue
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            decoded = {}
        role = ""
        if isinstance(decoded, Mapping):
            role = str(decoded.get("role") or "").casefold()
        estimated = estimate_tokens(raw)
        if role in _SYSTEM_ROLES:
            system_tokens += estimated
        else:
            message_tokens += estimated
    return {
        "system_tokens": system_tokens,
        "messages_tokens": message_tokens,
    }


def _share(tokens: int, total: int) -> float:
    return round(tokens / total, 4) if total > 0 else 0.0


def component_view(
    *,
    occupancy_tokens: int,
    estimate: Mapping[str, Any] | None,
    unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """Project the measured prompt into system / tools / message shares.

    ``system`` and ``messages`` come from the estimator over the exact sent
    boundary.  Whatever measured prompt remains is reported as ``tools``: it
    covers tool schemas, the Provider envelope, cached-prefix accounting and
    estimator error, and is labelled as a remainder rather than a measurement.
    """

    tokens = max(0, int(occupancy_tokens or 0))
    if tokens <= 0 or not estimate:
        if (
            unavailable_reason
            and tokens > 0
            and unavailable_reason
            not in {"no_measured_context", "no_boundary_estimate"}
        ):
            # The measurement exists but cannot be attributed to one boundary,
            # so the total is reported without a split.
            return {
                "available": False,
                "reason": unavailable_reason,
                "occupancy_tokens": tokens,
            }
        return {
            "available": False,
            "reason": "no_measured_context" if tokens <= 0 else "no_boundary_estimate",
        }
    system_tokens = max(0, int(estimate.get("system_tokens") or 0))
    messages_tokens = max(0, int(estimate.get("messages_tokens") or 0))
    if system_tokens + messages_tokens > tokens:
        # The estimate cannot be reconciled with the measured prompt, so no
        # share would be truthful. Report the measurement without a split.
        return {
            "available": False,
            "reason": "estimate_exceeds_measurement",
            "occupancy_tokens": tokens,
        }
    tools_tokens = tokens - system_tokens - messages_tokens
    return {
        "available": True,
        "occupancy_tokens": tokens,
        "source": COMPONENT_SOURCE,
        "parts": {
            "system": {"tokens": system_tokens, "share": _share(system_tokens, tokens)},
            "tools": {"tokens": tools_tokens, "share": _share(tools_tokens, tokens)},
            "messages": {
                "tokens": messages_tokens,
                "share": _share(messages_tokens, tokens),
            },
        },
    }


def utilization_view(*, tokens: int, window_tokens: int | None) -> dict[str, Any] | None:
    """Return occupancy against a caller-supplied target window, if known."""

    if window_tokens is None:
        return None
    try:
        window = int(window_tokens)
    except (TypeError, ValueError):
        return None
    if window <= 0:
        return None
    used = max(0, int(tokens or 0))
    return {
        "window_tokens": window,
        "ratio": round(used / window, 4),
        "remaining_tokens": max(0, window - used),
        "window_source": "caller",
    }


def context_view(
    *,
    tokens: int,
    token_source: str,
    observed_at: str,
    turn_id: str,
    provider: str,
    model: str,
    estimate: Mapping[str, Any] | None,
    component_unavailable_reason: str | None = None,
    window_tokens: int | None = None,
) -> dict[str, Any]:
    """Describe the latest observed context occupancy and its composition."""

    used = max(0, int(tokens or 0))
    return {
        "format": CONTEXT_OCCUPANCY_FORMAT,
        "available": used > 0,
        "tokens": used,
        "token_source": str(token_source or "unknown"),
        "observed_at": str(observed_at or ""),
        "turn_id": str(turn_id or ""),
        "provider": str(provider or ""),
        "model": str(model or ""),
        "components": component_view(
            occupancy_tokens=used,
            estimate=estimate,
            unavailable_reason=component_unavailable_reason,
        ),
        "utilization": utilization_view(tokens=used, window_tokens=window_tokens),
        "display_only": True,
    }


def _first_route_target(route: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return the configured direct target, else the first frozen profile."""

    routes = route.get("routes")
    if isinstance(routes, Mapping):
        for name in ("direct", "immediate_response"):
            entry = routes.get(name)
            if isinstance(entry, Mapping) and (entry.get("provider") or entry.get("model")):
                return (
                    str(entry.get("provider") or ""),
                    str(entry.get("model") or ""),
                    str(entry.get("reasoning") or ""),
                )
    profiles = route.get("profiles")
    if isinstance(profiles, list):
        for entry in profiles:
            if isinstance(entry, Mapping) and (entry.get("provider") or entry.get("model")):
                return (
                    str(entry.get("provider") or ""),
                    str(entry.get("model") or ""),
                    str(entry.get("reasoning") or ""),
                )
    return "", "", ""


def route_view(
    *,
    route: Mapping[str, Any] | None,
    active_provider: str,
    active_model: str,
    active_pricing_revision: str,
    routing_revision: int,
    provider_context_generation: int,
) -> dict[str, Any]:
    """Describe the effective Provider/model/effort for the Session.

    The Provider and model that actually served the latest request win; when a
    Session has not called a Provider yet the frozen route snapshot supplies
    the configured target instead.
    """

    snapshot = dict(route or {})
    configured_provider, configured_model, configured_reasoning = _first_route_target(
        snapshot
    )
    provider = str(active_provider or configured_provider)
    model = str(active_model or configured_model)
    return {
        "provider": provider,
        "model": model,
        "effort": str(snapshot.get("effort") or ""),
        "reasoning": configured_reasoning,
        "routing_mode": str(snapshot.get("routing_mode") or ""),
        "voice_origin_active": bool(snapshot.get("voice_origin_active")),
        "observed_from_request": bool(active_provider or active_model),
        "routing_revision": int(routing_revision or 0),
        "provider_context_generation": int(provider_context_generation or 0),
        "pricing_revision": str(active_pricing_revision or ""),
    }
