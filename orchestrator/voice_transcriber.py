"""
Instance-configured Compute STT or isolated local faster-whisper transcription.

Provides GPU-accelerated (CUDA) or CPU-based speech-to-text for all agents.
Transcript-first voice routes use the selected service before Engine dispatch.
PAO owns their shared confirmation and discard contract; authorized native
voice routes consume audio independently of their derived audit transcript.

Device selection priority:
  1. CUDA GPU  (if available — requires nvidia GPU + CUDA toolkit)
  2. CPU       (automatic fallback — fast on modern AMD/Intel chips)

Model is loaded lazily on first transcription and kept in memory for
subsequent calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from orchestrator import voice_transcription_worker
from orchestrator.config_json import read_config_json
from orchestrator.media_runtime import configured_media_executable
from orchestrator.voice_transcription_result import (
    TranscriptionFailed, TranscriptionFailure, TranscriptionProtocolError,
    TranscriptionResult, transcription_failure, transcription_segments,
)
from orchestrator.compute_services import (
    ComputeReference, ComputeRequirements, ComputeServiceClient, ComputeServiceError,
    ComputeServiceDirectory, ComputeServicesConfig,
)

logger = logging.getLogger("VoiceTranscriber")

# Defaults — can be overridden via GlobalConfig / agents.json
DEFAULT_MODEL_SIZE = voice_transcription_worker.DEFAULT_MODEL_SIZE
DEFAULT_LANGUAGE = None  # None = auto-detect
EXTERNAL_TRANSCRIPTION_TIMEOUT_SECONDS = 900.0


def _transcription_configuration() -> tuple[Path, dict]:
    root = Path(os.environ.get("BRIDGE_HOME") or os.environ.get("HASHI_SOURCE_ROOT")
                or Path(__file__).resolve().parents[1])
    try:
        config = read_config_json(root / "state" / "platform" / "transcription.json")
    except FileNotFoundError:
        return root, {}
    if config.get("provider", "local") not in {"local", "compute"}:
        raise ValueError("transcription provider is unsupported")
    return root, config


def _external_python() -> str:
    """Resolve an optional isolated transcription interpreter.

    Native transcription packages are Function dependencies. Instances that
    keep them outside the stable HASHI runtime point at that environment here;
    no package from it is imported into the Function Worker.
    """

    override = str(os.environ.get("HASHI_TRANSCRIPTION_PYTHON") or "").strip()
    if override:
        return override
    bridge_home = str(os.environ.get("BRIDGE_HOME") or "").strip()
    if not bridge_home:
        return ""
    config_path = Path(bridge_home) / "state" / "platform" / "transcription.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return ""
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("transcription platform configuration is unreadable") from exc
    if not isinstance(config, dict):
        raise ValueError("transcription platform configuration must be an object")
    python = config.get("python", "")
    if not isinstance(python, str):
        raise ValueError("transcription platform python must be a string")
    return python.strip()


_SAMPLE_RATE = 16_000
_PCM_SECOND = 2 * _SAMPLE_RATE
_MAX_RECORDING_SECONDS = 2 * 60 * 60


def _quiet_cut(pcm: bytes, end: int) -> int:
    """Prefer the latest quiet 20 ms in the last two seconds. Never drop samples."""
    step = _PCM_SECOND // 50
    start = max(end // 2, end - 2 * _PCM_SECOND)
    samples = memoryview(pcm).cast("h")
    return min(range(end, start, -step),
               key=lambda i: sum(abs(v) for v in samples[(i - step)//2:i//2]))


def _hub_compute_client(root: Path, origin: str) -> ComputeServiceClient:
    """Bind the scoped guest credential to the provisioned gateway only."""
    class GuestClient(ComputeServiceClient):
        def _headers(self, node):
            if (node.id != "msi-compute" or node.base_url.rstrip("/") != origin
                    or node.credential_ref != "secrets://deepseek-api_key"
                    or node.manifest_path != "/api/overview"):
                raise ComputeServiceError("compute_credential_missing")
            token = read_config_json(root / "secrets.json").get("deepseek-api_key")
            if not isinstance(token, str) or not token.strip():
                raise ComputeServiceError("compute_credential_missing")
            return {"Accept": "application/json", "Authorization": "Bearer " + token}

    return GuestClient()


async def transcribe_parts(path: Path, submit, *, seconds: int = 29,
                           recording_limit: int = _MAX_RECORDING_SECONDS) -> str:
    """Decode once. Bound memory and let the service pace the decoder."""
    import io
    import wave

    # Force a local audio demuxer. Never let an uploaded playlist select URLs.
    demux = {".wav": "wav", ".mp3": "mp3", ".flac": "flac", ".m4a": "mov",
             ".mp4": "mov", ".webm": "matroska", ".ogg": "ogg", ".aac": "aac"}
    proc = await asyncio.create_subprocess_exec(
        configured_media_executable("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-f", demux[path.suffix.lower()], "-i", str(path.resolve()),
        "-map", "0:a:0", "-ac", "1", "-ar", str(_SAMPLE_RATE), "-f", "s16le",
        "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    limit = seconds * _PCM_SECOND
    total = 0
    pending = b""
    parts = []
    try:
        while True:
            try:
                pending += await asyncio.wait_for(
                    proc.stdout.readexactly(limit + 2 - len(pending)), timeout=45)
            except asyncio.IncompleteReadError as eof:
                pending += eof.partial
                if await asyncio.wait_for(proc.wait(), 10) or not pending:
                    raise ValueError("Cannot decode recording")
                final = True
            else:
                final = False
            # Allow the final MediaRecorder timeslice and encoder padding.
            if total + len(pending) > (recording_limit + 1) * _PCM_SECOND:
                raise ValueError("Recording exceeds ten minutes" if recording_limit == 600 else "Recording exceeds two hours")
            cut = len(pending) if final else _quiet_cut(pending, limit)
            block, pending = pending[:cut], pending[cut:]
            total += cut
            if any(block):
                buf = io.BytesIO()
                with wave.open(buf, "wb") as out:
                    out.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", ""))
                    out.writeframes(block)
                text = (await submit(buf.getvalue())).strip()
                if text:
                    parts.append(text)
            if final:
                return "\n".join(parts)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()


class VoiceTranscriber:
    """Singleton-style local Whisper transcriber with lazy model loading."""

    def __init__(self, model_size: str = DEFAULT_MODEL_SIZE, language: str | None = DEFAULT_LANGUAGE):
        self.model_size = model_size
        self.language = language
        self._model = None
        self._device = None
        self._compute_type = None
        self._lock = asyncio.Lock()
        self._external_process = None
        self._external_process_python = ""
        self._external_request_sequence = 0

    def _load_model(self):
        """Load the faster-whisper model. Called once on first use."""
        if self._model is not None:
            return

        from faster_whisper import WhisperModel

        # Detect best available device
        device, compute_type = self._detect_device()
        self._device = device
        self._compute_type = compute_type

        logger.info(
            f"Loading Whisper model '{self.model_size}' on {device} "
            f"(compute_type={compute_type})..."
        )
        self._model = WhisperModel(
            self.model_size,
            device=device,
            compute_type=compute_type,
        )
        logger.info(f"Whisper model loaded successfully on {device}.")

    @staticmethod
    def _detect_device() -> tuple[str, str]:
        """Detect best available compute device."""
        try:
            import torch
            if torch.cuda.is_available():
                gpu_name = torch.cuda.get_device_name(0)
                logger.info(f"CUDA GPU detected: {gpu_name}")
                return "cuda", "float16"
        except ImportError:
            pass

        # CTranslate2 (used by faster-whisper) can also check CUDA directly
        try:
            import ctranslate2
            if "cuda" in ctranslate2.get_supported_compute_types("cuda"):
                logger.info("CUDA available via CTranslate2")
                return "cuda", "float16"
        except Exception:
            pass

        logger.info("No CUDA GPU found, using CPU for Whisper inference.")
        return "cpu", "int8"

    async def transcribe(self, audio_path: str | Path) -> str:
        """Compatibility text API; errors contain safe codes and a diagnostic reference."""
        return (await self.transcribe_result(audio_path)).legacy_text()

    async def transcribe_result(self, audio_path: str | Path, *, include_segments: bool = False) -> TranscriptionResult:
        """Return immutable facts for this call, independently of Engine and PAO state."""
        phase = "input"
        try:
            audio_path = Path(audio_path)
            if not audio_path.is_file():
                raise FileNotFoundError()
            phase = "configuration"
            root, config = _transcription_configuration()
            if config.get("provider") == "compute":
                phase = "compute"
                text = await self._transcribe_compute(audio_path, root, config)
            else:
                external_python = _external_python()
                if external_python:
                    phase = "external"
                    text = await self._transcribe_external(audio_path, external_python, include_segments=True) if include_segments else await self._transcribe_external(audio_path, external_python)
                else:
                    loop = asyncio.get_running_loop()
                    phase = "model"
                    async with self._lock:
                        if self._model is None:
                            await loop.run_in_executor(None, self._load_model)
                    phase = "local"
                    if include_segments:
                        text = await loop.run_in_executor(None, lambda: self._transcribe_sync(str(audio_path), include_segments=True))
                    else:
                        text = await loop.run_in_executor(None, self._transcribe_sync, str(audio_path))
            segments = ()
            if include_segments and isinstance(text, dict):
                segments = transcription_segments(text.get("segments", []))
                text = text.get("text")
            if not isinstance(text, str):
                raise TranscriptionProtocolError()
            return TranscriptionResult(text=text, segments=segments)
        except Exception as error:
            failure = transcription_failure(error, phase=phase)
            logger.exception("Transcription failure: %s", json.dumps(failure.as_dict()))
            return TranscriptionResult(failure=failure)

    async def _transcribe_compute(self, audio_path: Path, root: Path, config: dict) -> str:
        reference = config.get("compute")
        if not isinstance(reference, dict):
            raise ValueError("transcription Compute reference is required")
        selected = ComputeReference(**reference)
        suffix = audio_path.suffix.casefold()
        if suffix not in {".wav", ".ogg", ".mp3", ".m4a", ".webm", ".flac", ".mp4", ".aac"}:
            raise ValueError("transcription audio format is unsupported")
        from orchestrator.audio_assets import MAX_AUDIO_ASSET_BYTES
        size = audio_path.stat().st_size
        if not 1 <= size <= MAX_AUDIO_ASSET_BYTES:
            raise ValueError("Invalid recording size")
        origin = os.environ.get("HASHI_HUB_VOICE_ORIGIN", "").rstrip("/")
        async with self._lock:
            client = _hub_compute_client(root, origin) if origin else ComputeServiceClient()
            directory = ComputeServiceDirectory(
                ComputeServicesConfig(root / "compute_services.json"), client=client
            )
            refreshed = await directory.refresh()
            resolved = refreshed.catalogue.resolve(
                selected,
                ComputeRequirements(
                    input_modalities=frozenset({"audio"}),
                    output_modalities=frozenset({"text"}),
                    protocols=frozenset({"openai.audio.transcriptions"}),
                    locations=frozenset({"local", "lan"}),
                ),
            )

        async def submit(audio: bytes, extension: str = ".wav") -> str:
            # Release the shared lock between parts so short messages can proceed.
            async with self._lock:
                result = await client.transcribe(
                    resolved, audio, filename="utterance" + extension, language=self.language
                )
            return result["text"].strip()

        request_limit = 8 * 1024 * 1024
        if not origin and size <= request_limit:
            with audio_path.open("rb") as handle:
                audio = handle.read(request_limit + 1)
            if len(audio) != size:
                raise ValueError("Recording changed during read")
            try:
                return await submit(audio, suffix)
            except ComputeServiceError as error:
                if error.code != "compute_audio_limit":
                    raise
        # Keep decoder output below the server duration limit, including padding.
        audio_caps = getattr(resolved.offering, "audio", None)
        duration = getattr(audio_caps, "max_duration_seconds", None)
        seconds = min(29, max(1, int(duration) - 1)) if duration else 29
        if origin:
            # Bound decoded duration even for small, highly compressed uploads.
            return await transcribe_parts(audio_path, submit, seconds=seconds, recording_limit=600)
        return await transcribe_parts(audio_path, submit, seconds=seconds)

    def _detach_external_process(self):
        process = self._external_process
        self._external_process = None
        self._external_process_python = ""
        return process

    async def aclose(self) -> None:
        """Close the isolated helper and wait for its stdio transports."""

        process = self._detach_external_process()
        if process is None:
            return
        stdin = process.stdin
        if stdin is not None:
            stdin.close()
            wait_closed = getattr(stdin, "wait_closed", None)
            if callable(wait_closed):
                try:
                    await wait_closed()
                except (BrokenPipeError, ConnectionError):
                    pass
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                process.terminate()
                await process.wait()

    async def _ensure_external_process(self, python: str):
        process = self._external_process
        if (
            process is not None
            and process.returncode is None
            and self._external_process_python == python
        ):
            return process
        await self.aclose()
        worker_path = Path(voice_transcription_worker.__file__).resolve()
        process = await asyncio.create_subprocess_exec(
            python,
            "-I",
            "-B",
            str(worker_path),
            "--serve",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(worker_path.parent.parent),
        )
        if process.stdin is None or process.stdout is None:
            process.terminate()
            raise RuntimeError("isolated transcription worker has no JSON channel")
        self._external_process = process
        self._external_process_python = python
        return process

    async def _read_external_result(self, process, request_id: str) -> dict:
        total_bytes = 0
        for _ in range(1000):
            raw = await process.stdout.readline()
            if not raw:
                raise TranscriptionProtocolError("isolated transcription worker exited without a result")
            total_bytes += len(raw)
            if total_bytes > voice_transcription_worker.MAX_OUTPUT_BYTES:
                raise TranscriptionProtocolError("isolated transcription worker output exceeded its limit")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith(voice_transcription_worker.RESULT_PREFIX):
                continue
            try:
                payload = json.loads(
                    line[len(voice_transcription_worker.RESULT_PREFIX) :]
                )
            except json.JSONDecodeError as exc:
                raise TranscriptionProtocolError(
                    "isolated transcription worker returned invalid JSON"
                ) from exc
            if not isinstance(payload, dict):
                raise TranscriptionProtocolError("isolated transcription worker returned an invalid result")
            if (type(payload.get("version")) is not int
                    or payload.get("version") != voice_transcription_worker.PROTOCOL_VERSION):
                raise TranscriptionProtocolError("isolated transcription worker protocol does not match")
            if payload.get("id") != request_id:
                raise TranscriptionProtocolError("isolated transcription worker response ID does not match")
            return payload
        raise TranscriptionProtocolError("isolated transcription worker returned too many log lines")

    async def _transcribe_external(self, audio_path: Path, python: str, *, include_segments: bool = False):
        async with self._lock:
            process = await self._ensure_external_process(python)
            self._external_request_sequence += 1
            request_id = str(self._external_request_sequence)
            request = {
                "version": voice_transcription_worker.PROTOCOL_VERSION,
                "id": request_id,
                "audio_path": str(audio_path.resolve()),
                "model_size": self.model_size,
                "language": self.language,
                **({"include_segments": True} if include_segments else {}),
            }
            try:
                process.stdin.write(
                    (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
                )
                await process.stdin.drain()
                payload = await asyncio.wait_for(
                    self._read_external_result(process, request_id),
                    timeout=EXTERNAL_TRANSCRIPTION_TIMEOUT_SECONDS,
                )
            except (Exception, asyncio.CancelledError):
                await self.aclose()
                raise
        if not payload.get("ok"):
            failure = TranscriptionFailure.from_dict(payload.get("failure"))
            if failure is None:
                failure = transcription_failure(TranscriptionProtocolError(), phase="external")
            raise TranscriptionFailed(failure)
        self._device = str(payload.get("device") or "") or None
        self._compute_type = str(payload.get("compute_type") or "") or None
        logger.info(
            "Isolated transcription complete: device=%s language=%s duration=%.1fs",
            self._device or "unknown",
            str(payload.get("language") or "unknown"),
            float(payload.get("duration") or 0.0),
        )
        return payload if include_segments else str(payload.get("text") or "").strip()

    def _transcribe_sync(self, audio_path: str, *, include_segments: bool = False):
        """Synchronous transcription (runs in executor thread)."""
        segments, info = self._model.transcribe(
            audio_path,
            language=self.language,
            beam_size=5,
            vad_filter=True,  # skip silence for faster processing
        )
        detected_lang = info.language
        lang_prob = info.language_probability
        logger.info(
            f"Transcribing {audio_path}: detected_language={detected_lang} "
            f"(probability={lang_prob:.2f}), duration={info.duration:.1f}s"
        )

        parts, timed = [], []
        for segment in segments:
            parts.append(segment.text.strip())
            if include_segments:
                timed.append({"start": segment.start, "end": segment.end, "text": segment.text})

        text = " ".join(parts).strip()
        logger.info(f"Transcription complete: {len(text)} chars")
        return {"text": text, "segments": timed} if include_segments else text


# Module-level singleton — shared by all agents
_instance: VoiceTranscriber | None = None


def get_transcriber(model_size: str = DEFAULT_MODEL_SIZE, language: str | None = DEFAULT_LANGUAGE) -> VoiceTranscriber:
    """Get or create the shared VoiceTranscriber instance."""
    global _instance
    if _instance is None:
        _instance = VoiceTranscriber(model_size=model_size, language=language)
    return _instance
# HASHI-Fingerprint: hfp_30e2062c3f004366a351403e47b9d094
