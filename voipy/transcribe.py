"""Transcribe a finished Voipy take in a separate process."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

TAKE = re.compile(r"(?P<timestamp>\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_"
                  r"(?:(?P<number>\+?[0-9*#]{1,64}|unknown-number)_)?[a-z0-9_]{8}")
TRACKS = (("local.wav", "You"), ("remote.wav", "Other caller"))
DEFAULTS = {"endpoint": "", "model": "whisper-1", "key": ""}


def phone_number(target):
    match = re.search(r"<([^>]+)>", target)
    address = match[1] if match else target.strip()
    user = re.sub(r"^(?:sips?|tel):", "", address, flags=re.IGNORECASE).split("@", 1)[0]
    user = unquote(re.split(r"[;?]", user, maxsplit=1)[0])
    number = re.sub(r"[ ().-]", "", user)
    if re.fullmatch(r"\+?[0-9*#]{1,64}", number) and re.search(r"[0-9]", number):
        return number
    return "unknown-number"


def tracks(folder):
    if folder.is_symlink() or not folder.is_dir():
        return []
    sources = []
    for name, label in TRACKS:
        for path in (folder / f"{folder.name}_{name}", folder / name):
            if not path.is_symlink() and path.is_file():
                sources.append((path, label))
                break
    return sources


def api_settings(values):
    endpoint = values["endpoint"].strip().rstrip("/")
    if endpoint:
        url = urlsplit(endpoint)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or any(char in endpoint for char in "?#\\") or not re.fullmatch(r"[!-~]+", endpoint)):
            raise ValueError("Enter an API base URL without credentials, query, or fragment.")
        if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Use HTTPS for remote APIs. HTTP is allowed only on localhost.")
        if url.port == 0:
            raise ValueError("Enter a valid API port.")
    model, key = values["model"].strip(), values["key"].strip()
    if not model or len(model) > 256 or any(ord(char) < 32 for char in model):
        raise ValueError("Enter a valid API model name.")
    if key and not re.fullmatch(r'[!-~]{1,2048}', key):
        raise ValueError("Enter a valid API key without spaces.")
    return dict(endpoint=endpoint, model=model, key=key)


def run(command, error, *, timeout=3600, input_data=None):
    try:
        return subprocess.run(command, input=input_data, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(error) from exc


def whisper(audio, work):
    cli = shutil.which("whisper-cli")
    if not cli:
        raise ValueError("Install whisper.cpp (whisper-cli) to transcribe locally.")
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    model = data / "whisper.cpp/models/ggml-small.bin"
    if not model.is_file():
        raise ValueError("Download the Whisper Small model first. See the Voipy README.")
    if not shutil.which("ffmpeg"):
        raise ValueError("Install FFmpeg to prepare the call audio for Whisper.")
    wav = work / "input.wav"
    output = work / "whisper"
    srt = output.with_suffix(".srt")
    srt.unlink(missing_ok=True)
    run(["ffmpeg", "-nostdin", "-y", "-i", str(audio), "-ar", "16000", "-ac", "1",
         "-c:a", "pcm_s16le", str(wav)], "Could not convert the recording for Whisper.")
    run([cli, "-m", str(model), "-f", str(wav), "-l", "auto", "-osrt", "-of", str(output)],
        "Whisper could not transcribe the recording.")
    if not srt.is_file():
        raise ValueError("Whisper did not produce a transcript.")
    lines = []
    for block in re.split(r"\n\s*\n", srt.read_text().strip()):
        parts = block.splitlines()
        if len(parts) >= 3 and " --> " in parts[1]:
            lines.append(f"[{parts[1].split(' --> ', 1)[0].replace(',', '.')}] {' '.join(parts[2:])}")
    return "\n".join(lines)


def remote(audio, settings, work):
    if not shutil.which("curl"):
        raise ValueError("Install curl to use the transcription API.")
    endpoint = settings["endpoint"]
    if not endpoint:
        raise ValueError("Save an API base URL before uploading audio.")
    # Use a fixed filename for curl's multipart grammar and keep the key off argv.
    wav = work / "track.wav"
    shutil.copyfile(audio, wav)
    key = settings["key"].replace("\\", "\\\\").replace('"', '\\"')
    config = f'header = "Authorization: Bearer {key}"\n'.encode() if key else b""
    response = run(["curl", "-q", "--config", "-", "--silent", "--fail", "--max-time", "600",
                    "--connect-timeout", "15", "--proto", "=https,http", "--globoff",
                    "--form-string", f"model={settings['model']}", "--form-string", "response_format=json",
                    "--form", f"file=@{wav};type=audio/wav", "--url", endpoint + "/audio/transcriptions"],
                   "Transcription API request failed. Check the URL, model, key, and upload limits.",
                   timeout=610, input_data=config)
    try:
        text = json.loads(response)["text"]
        if isinstance(text, str):
            return text.strip()
    except (ValueError, KeyError, TypeError):
        pass
    raise ValueError("The transcription API did not return a JSON transcript.")


def transcribe(folder, backend, config_path):
    sources = tracks(folder)
    if not sources:
        raise ValueError("The recording has no audio tracks.")
    settings = api_settings(json.loads(config_path.read_text())) if backend == "api" else None
    sections = []
    with tempfile.TemporaryDirectory(prefix="voipy-transcribe-", dir="/tmp") as directory:
        for audio, label in sources:
            work = Path(directory)
            text = remote(audio, settings, work) if backend == "api" else whisper(audio, work)
            sections.append(f"{label}\n\n{text or '[No speech detected]'}")
        # Write beside the target so replacement stays atomic across filesystems.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as out:
            path = Path(out.name)
            try:
                out.write("\n\n---\n\n".join(sections) + "\n")
                out.close()
                path.replace(folder / "transcript.txt")
            finally:
                path.unlink(missing_ok=True)


def terminate(_signal, _frame):
    raise SystemExit(1)


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, terminate)
    try:
        transcribe(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except ValueError as exc:
        print(exc)
        sys.exit(1)
    except OSError:
        print("Could not read the recording or write transcript.txt.")
        sys.exit(1)
