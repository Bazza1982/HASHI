"""Approved OpenRouter Call defaults; credentials stay in instance configuration."""

from .config import OPENROUTER_API_BASE


from .voice_catalog import GEMINI_VOICES

_VOICE_STYLES = {name: style for name, (_gender, style) in GEMINI_VOICES.items()}

# The cloud target a declaration bootstrapped without a catalogue names; the
# read-time repair only follows the instance catalogue away from this value.
BUILTIN_TTS_TARGET = "openrouter-gemini-tts"
# The voice a bootstrap pairs with that target: the read-time repair only
# follows the catalogue while the slot is still exactly this one.
BUILTIN_TTS_VOICE = "Achernar"
# Key written into a declaration this module bootstrapped. The read-time
# repair follows the catalogue only while it is present: the published
# example names exactly the same slot, and an administrator may copy it.
BOOTSTRAP_KEY = "bootstrap"


def default_tts_slot(candidates):
    """Pick a default TTS slot from ``(target_id, voice_ids)`` pairs.

    One rule for the bootstrap declaration and for a repaired catalogue, so a
    default derived at either moment names the same service.
    """

    usable = [
        (target_id, tuple(voice_ids))
        for target_id, voice_ids in candidates
        if voice_ids
    ]
    if not usable:
        return None
    preferred = BUILTIN_TTS_TARGET
    selected = next((row for row in usable if row[0] == preferred), usable[0])
    return {"target_id": selected[0], "voice_id": selected[1][0], "options": {}}


def default_call_configuration(*, voice_catalog=None):
    common = {
        "adapter": "openai_compatible",
        "location": "cloud",
        "base_url": OPENROUTER_API_BASE,
        "credential_ref": "secrets://openrouter-api_key",
        "options": {},
    }
    targets = [
        {
            **common,
            "id": "openrouter-whisper",
            "kind": "stt",
            "label": "Whisper Large V3 (OpenRouter)",
            "model": "openai/whisper-large-v3",
        },
        {
            **common,
            "id": "openrouter-gemini-vision",
            "kind": "vision",
            "label": "Gemini 3.8 Flash visual snapshot (OpenRouter)",
            "model": "google/gemini-3.8-flash",
        },
    ]
    if voice_catalog is None:
        targets.insert(
            1,
            {
                **common,
                "id": BUILTIN_TTS_TARGET,
                "kind": "tts",
                "label": "Gemini 3.8 Flash-Lite TTS (OpenRouter)",
                "model": "google/gemini-3.8-flash-lite-tts",
                "audio_format": "pcm",
                "voices": list(_VOICE_STYLES),
                "voice_styles": dict(_VOICE_STYLES),
                "options": {"style": {"type": "string", "max_length": 160}},
            },
        )
        tts_profile = {
            "target_id": BUILTIN_TTS_TARGET,
            "voice_id": BUILTIN_TTS_VOICE,
            "options": {},
        }
    else:
        # A catalogue may legally disable every builtin service. That still has
        # to produce a declaration: the missing-voice diagnosis belongs to the
        # Call boundary (call_tts_catalog_empty) and must not block API startup.
        tts_profile = default_tts_slot(
            (service_id, voice_catalog.voice_ids(service_id))
            for service_id in voice_catalog.service_ids
        )
    default_profile = {
        "stt": {"target_id": "openrouter-whisper", "options": {}},
        "vision": {"target_id": "openrouter-gemini-vision", "options": {}},
    }
    if tts_profile is not None:
        default_profile["tts"] = tts_profile
    document = {
        "version": 1,
        "enabled": True,
        "targets": targets,
        "default_profile": default_profile,
        "profiles": {},
    }
    if tts_profile is not None:
        document[BOOTSTRAP_KEY] = {"tts": True}
    return document
