import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

WORKER = Path(__file__).resolve().parents[1] / "voipy/transcribe.py"


class TranscriptionTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("curl"), "curl is required")
    def test_api_sends_each_track_and_keeps_previous_text_on_error(self):
        requests = []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, self.headers["Authorization"], data))
                if len(requests) > 2:
                    self.send_error(400)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"text": f"Track {len(requests)}"}).encode())

        with tempfile.TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Endpoint) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                folder = Path(directory) / "2026-12-06_11-23-45_+12025550142_abcd1234"
                folder.mkdir()
                (folder / f"{folder.name}_local.wav").write_bytes(b"outgoing audio")
                (folder / f"{folder.name}_remote.wav").write_bytes(b"incoming audio")
                config = folder / "config.json"
                config.write_text(json.dumps({"endpoint": f"http://127.0.0.1:{server.server_port}/v1",
                                              "model": "asr-test", "key": "test-secret"}))
                command = [sys.executable, "-B", str(WORKER), str(folder), "api", str(config)]
                first = subprocess.run(command, capture_output=True, timeout=10)
                self.assertEqual(first.returncode, 0, first.stdout)
                self.assertEqual(len(requests), 2)
                for (path, auth, data), expected in zip(requests, (b"outgoing audio", b"incoming audio")):
                    self.assertEqual(path, "/v1/audio/transcriptions")
                    self.assertEqual(auth, "Bearer test-secret")
                    self.assertIn(expected, data)
                    self.assertIn(b"asr-test", data)
                transcript = folder / "transcript.txt"
                text = transcript.read_text()
                self.assertEqual(text, "You\n\nTrack 1\n\n---\n\nOther caller\n\nTrack 2\n")
                self.assertEqual(transcript.stat().st_mode & 0o777, 0o600)
                second = subprocess.run(command, capture_output=True, timeout=10)
                self.assertNotEqual(second.returncode, 0)
                self.assertNotIn(b"test-secret", second.stdout + second.stderr)
                self.assertEqual(transcript.read_text(), text)
            finally:
                server.shutdown()
                worker.join(timeout=2)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    def test_local_resamples_and_formats_whisper_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "whisper-cli"
            cli.write_text(f"#!{sys.executable}\n" + """import sys, wave
from pathlib import Path
args = sys.argv
assert args[args.index('-m') + 1].endswith('/ggml-small.bin')
with wave.open(args[args.index('-f') + 1], 'rb') as audio:
    assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (16000, 1, 2)
Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:01,200 --> 00:00:02,000\\nHi there\\n')
""")
            cli.chmod(0o700)
            model = root / "whisper.cpp/models/ggml-small.bin"
            model.parent.mkdir(parents=True)
            model.touch()
            with wave.open(str(root / "local.wav"), "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(1600))
            result = subprocess.run([sys.executable, "-B", str(WORKER), directory, "local", "unused"],
                                    env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                                         "XDG_DATA_HOME": directory}, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual((root / "transcript.txt").read_text(), "You\n\n[00:00:01.200] Hi there\n")
