"""Long Compute dictation, including fail-closed partial results."""
import asyncio
import io
import shutil
import wave

from orchestrator.voice_transcriber import transcribe_parts

import pytest


pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Needs FFmpeg")


@pytest.mark.asyncio
async def test_split_preserves_all_samples_and_order(tmp_path):
    source = tmp_path / "recording.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(b"\x01\x04" * 16000 * 61)
    calls = []

    async def submit(data):
        with wave.open(io.BytesIO(data)) as chunk:
            assert chunk.getnframes() <= 30 * 16000
            calls.append(chunk.getnframes())
        return str(len(calls))

    result = await transcribe_parts(source, submit)
    assert result.split() == ["1", "2", "3"]
    assert sum(calls) == 61 * 16000

    async def fail(data):
        if len(calls) == 4:
            raise RuntimeError("second part")
        return await submit(data)
    with pytest.raises(RuntimeError, match="second part"):
        await asyncio.wait_for(transcribe_parts(source, fail), 10)


@pytest.mark.asyncio
async def test_cancel_stops_decoder_without_submitting_more_parts(tmp_path):
    source = tmp_path / "long.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(b"\x02\x03" * 16000 * 92)
    entered = asyncio.Event()
    calls = []

    async def submit(data):
        calls.append(len(data))
        entered.set()
        await asyncio.Future()

    task = asyncio.create_task(transcribe_parts(source, submit))
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_no_speech_between_spoken_parts_keeps_both_in_order(tmp_path):
    source = tmp_path / "meeting.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        # Nonzero input reaches Compute even during a pause with room noise.
        stream.writeframes(b"\x01\x04" * 16000 * 61)
    responses = iter(("first", "", "last"))

    async def submit(data):
        return next(responses)

    assert await transcribe_parts(source, submit) == "first\nlast"
