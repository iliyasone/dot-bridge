"""Voice notes. Optional local programs consume only standard input, never shell strings."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .dot import BridgeError, check_text
from .media import File


def pipe(args, data, timeout):
    return subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=True).stdout


def recognize(dot, audio):
    """If a local transcriber is selected, do not fall back to another transcription service."""
    try:
        if program := os.environ.get("DOT_BRIDGE_TRANSCRIBER"):
            path = Path(program).expanduser()
            if (
                not path.is_absolute()
                or not path.is_file()
                or path.suffix.lower() in (".bat", ".cmd")
            ):
                return ""
            return check_text(pipe([str(path)], audio, 90).decode("utf-8"))
        return dot.transcribe(audio)
    except (BridgeError, OSError, UnicodeError, subprocess.SubprocessError):
        return ""


def available():
    model = os.environ.get("DOT_BRIDGE_VOICE")
    return bool(
        model
        and Path(model).expanduser().is_file()
        and shutil.which("piper")
        and shutil.which("ffmpeg")
    )


def say(text):
    if not available():
        raise BridgeError("Read-aloud needs Piper, FFmpeg and a DOT_BRIDGE_VOICE model.")
    text = re.sub(r"([~\x60])\1\1[\s\S]*?\1\1\1", " ", text)
    text = re.sub(r"\[([^\]\n]+)\]\(https?://\S+\)", r"\1", text)
    text = re.sub(r"https?://\S+|[\x60*#]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text or len(text) > 5000:
        raise BridgeError("Select a text response of up to 5,000 characters.")
    model = Path(os.environ["DOT_BRIDGE_VOICE"]).expanduser().resolve()
    try:
        wav = pipe(["piper", "-m", str(model), "-f", "-"], text.encode("utf-8"), 60)
        data = pipe(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-protocol_whitelist",
                "pipe",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-vn",
                "-ac",
                "1",
                "-c:a",
                "libopus",
                "-b:a",
                "36k",
                "-f",
                "ogg",
                "pipe:1",
            ],
            wav,
            20,
        )
        if not data.startswith(b"OggS"):
            raise ValueError
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        raise BridgeError("Could not synthesize this response with the configured voice.") from e
    return File("reply.ogg", "audio/ogg", data)
