"""One endpoint identity rule for capability discovery.

Hashi Compute reports per-model capabilities (vision modalities, reasoning
efforts) from ``/v1/model-capabilities``. Those records belong to the endpoint
that served them, so the adapter that records and the contract that resolves
must agree on what "the endpoint" is. They used to disagree: the adapter kept
the resolved chat-completions path (``https://gw/hashi/v1/chat/completions``)
while the contract kept only ``scheme://host:port``. A record written through
``hli_url`` therefore never matched a lookup made from ``base_url``, and two
proxies sharing a host but differing in path prefix collapsed into one identity.

``chat_completions_url`` is the single URL rule; ``endpoint_scope`` is the
single record key derived from it. Both ``adapters.openai_compatible_api`` and
the capability registries call these, so an endpoint is named one way only.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

# Same precedence the HLI adapter resolves its own endpoint with, so a lookup
# derived from configuration names the endpoint the adapter recorded.
BASE_URL_KEYS = (
    "hli_url",
    "chat_completions_url",
    "base_url",
    "endpoint",
    "openrouter_url",
    "api_base",
)


# The endpoint an engine connects to when its row names no URL. It lives here
# so the adapter that records a capability and the lookups that resolve one
# cannot disagree about where the default endpoint is.
DEFAULT_CHAT_COMPLETIONS_URLS = {
    "hli-api": "http://127.0.0.1:19446/v1/chat/completions",
}


def default_chat_completions_url(engine: object) -> str:
    """URL *engine* connects to when its configuration names none, or ``""``."""

    return DEFAULT_CHAT_COMPLETIONS_URLS.get(
        str(engine or "").strip().casefold(), ""
    )


def chat_completions_url(value: object) -> str:
    """Validate a base URL and resolve its chat-completions endpoint."""

    raw = str(value or "").strip()
    if not raw:
        raise ValueError(
            "openai-compatible-api requires base_url or chat_completions_url"
        )
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("openai-compatible-api endpoint must be a plain HTTP(S) URL")
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def endpoint_scope(value: object) -> str:
    """Identity of the endpoint a capability record belongs to.

    Never raises: an endpoint that is not a plain HTTP(S) URL keeps a trimmed,
    case-folded form so non-HTTP transports still get a stable key.
    """

    text = str(value or "").strip()
    if not text:
        return ""
    try:
        text = chat_completions_url(text)
    except ValueError:
        return text.rstrip("/").casefold()
    parsed = urlsplit(text)
    host = (parsed.hostname or "").casefold()
    if not host:
        return text.rstrip("/").casefold()
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.casefold()}://{host}{port}{parsed.path.rstrip('/')}"


def scope_from_config(config: object, *, engine: str = "") -> str:
    """Endpoint identity declared by *config*, or ``""`` when it names none.

    Accepts either a flat endpoint mapping or an ``agents.json`` row whose
    endpoint lives under ``extra`` (which is where the HLI adapter reads it).
    A row that names no endpoint still connects somewhere, so *engine*'s own
    default endpoint applies: the lookup has to meet the record the adapter
    wrote for that same default instead of treating it as unknown.
    """

    if not isinstance(config, Mapping):
        return ""
    extra = config.get("extra")
    scope = _first_scope(extra) or _first_scope(config)
    return scope or endpoint_scope(default_chat_completions_url(engine))


def _first_scope(config: object) -> str:
    if not isinstance(config, Mapping):
        return ""
    for name in BASE_URL_KEYS:
        raw = config.get(name)
        if not isinstance(raw, str) or not raw.strip():
            continue
        scope = endpoint_scope(raw)
        if scope:
            return scope
    return ""
