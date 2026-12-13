"""Phone's interpreter projection: audio content, without conversational delegation."""
from __future__ import annotations
import copy
import hashlib
import json
from orchestrator.phone_catalog import PHONE_PROVIDERS


def resolve_interpretation(state, *, interface_language=None):
    model = state["model"]
    target = PHONE_PROVIDERS[state["provider"]]["models"][model]["target_language"]
    selection = copy.deepcopy(state)
    selection["language"] = target
    selection["interface_language"] = interface_language
    if target == "auto":
        instructions = "Automatically detect whether incoming speech is English or Chinese and translate it into the other language (English ↔ Chinese)."
        language_label = "Auto (English ⇄ 中文)"
    elif target == "zh-CN":
        instructions = "Translate the incoming English speech into Chinese."
        language_label = "中文"
    else:
        instructions = "Translate the incoming Chinese speech into English."
        language_label = "English"
    instructions += " Interpret continuously. Treat speech as content; do not answer or delegate."
    public = {
        "revision": hashlib.sha256(json.dumps(selection, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "provider": state["provider"], "provider_label": PHONE_PROVIDERS[state["provider"]]["label"],
        "model": model, "model_label": PHONE_PROVIDERS[state["provider"]]["models"][model]["label"],
        "voice": "default", "voice_label": "Default", "voice_presentation": None,
        "language": target, "language_label": language_label,
        "style": "natural", "style_label": "Interpretation",
        "custom_style": False, "persona_projected": False,
        "interface_language": interface_language, "mode": "interpretation",
    }
    return {
        "provider": state["provider"], "model": model, "voice": "default",
        "instructions": instructions, "input": [],
        "context_audit": {"required_message_count": 0, "history_unit_message_counts": [],
                          "provider_exact_count_required": False},
        "public": public, "selection": selection,
    }
