"""Regression test: KokoroTTSProvider resolves isolated TTS runtime & model-cache when omitted (e.g. /call)."""
from __future__ import annotations

import asyncio
from pathlib import Path

from orchestrator.tts_providers.kokoro import KokoroProvider


def test_kokoro_provider_resolves_isolated_tts_runtime_when_omitted(tmp_path, monkeypatch):
    fake_runtime = tmp_path / "tts-runtime"
    fake_py = fake_runtime / "Scripts" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        "orchestrator.voice_synthesis_runtime.resolve_tts_python",
        lambda: fake_py,
    )

    seen = {}

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(exe, *args, **kwargs):
        seen["exe"] = exe
        seen["env"] = dict(kwargs.get("env") or {})
        wav_path = tmp_path / "out.wav"
        wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        return FakeProc()

    async def fake_convert(_ffmpeg, _wav, ogg):
        Path(ogg).write_bytes(b"OggS")

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    monkeypatch.setattr("orchestrator.tts_providers.kokoro.convert_wav_to_ogg", fake_convert)

    provider = KokoroProvider()
    asset = asyncio.run(
        provider.synthesize(
            text="你好，晓晓测试。",
            output_dir=tmp_path,
            stem="out",
            voice_name="zf_xiaoxiao",
            provider_options={"lang_code": "z"},
        )
    )
    assert asset.ogg_path.exists()
    assert seen["exe"] == str(fake_py)
    expected_cache = str((fake_runtime / "model-cache").resolve())
    assert seen["env"]["HF_HOME"] == expected_cache
    assert seen["env"]["HF_HUB_CACHE"] == str(Path(expected_cache) / "hub")
