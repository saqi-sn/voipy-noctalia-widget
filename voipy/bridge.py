
"""Own a Baresip process and translate its private D-Bus events into UI state."""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from gi.repository import Gio, GLib

from transcribe import DEFAULTS, TAKE, TRACKS, api_settings, phone_number, tracks

BUS = "com.github.Baresip"
PLUGIN_DIR = Path(__file__).resolve().parent
RECORD_MODULE = "voipy_record.so"
USER = r"[A-Za-z0-9_.+%~-]+"
HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?"
TARGET = rf"(?:sips?:)?[A-Za-z0-9_.+%~*#-]+(?:@{HOST}(?:;transport=(?:udp|tcp|tls))?)?"
STAGES = {
    "CALL_INCOMING": "Incoming call", "CALL_OUTGOING": "Calling…",
    "CALL_RINGING": "Ringing…", "CALL_PROGRESS": "Connecting…",
    "CALL_ANSWERED": "Connecting…", "CALL_ESTABLISHED": "In call",
}


def module_directory():
    multiarch = sysconfig.get_config_var("MULTIARCH") or ""
    for prefix in (Path("/usr/local"), Path("/usr")):
        for lib in (prefix / "lib", prefix / "lib64", prefix / "lib" / multiarch):
            directory = lib / "baresip" / "modules"
            if (directory / "ctrl_dbus.so").is_file():
                return directory
    raise FileNotFoundError("Could not find the Baresip modules directory")


def account_line(profile):
    user, host = profile["user"], profile["host"]
    auth, password, transport = profile["auth"], profile["password"], profile["transport"]
    if not re.fullmatch(USER, user) or not re.fullmatch(HOST, host):
        raise ValueError("Enter a SIP username and a server hostname or IPv4 address.")
    if transport not in ("udp", "tcp", "tls") or (auth and not re.fullmatch(USER, auth)):
        raise ValueError("Check the authentication username and transport.")
    if password and not re.fullmatch(r'[^\s;\x00-\x1f\x7f]+', password):
        raise ValueError("Baresip account passwords cannot contain spaces, control characters or semicolons.")
    if max(map(len, (user, host, auth, password))) > 256:
        raise ValueError("An account field is too long.")
    return (f"<sip:{user}@{host};transport={transport}>;regint=300"
            + (f";auth_user={auth}" if auth else "")
            + (f";auth_pass={password}" if password else "") + "\n")


def recordings_directory():
    try:
        downloads = Path(subprocess.check_output(["xdg-user-dir", "DOWNLOAD"], text=True, timeout=1).strip())
    except (OSError, subprocess.SubprocessError):
        downloads = Path.home() / "Downloads"
    if not downloads.is_absolute() or downloads == Path.home():
        downloads = Path.home() / "Downloads"
    return downloads / "voipy-recordings"


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def stop_process(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class Bridge:
    def __init__(self, directory, mailbox):
        self.directory = directory
        self.mailbox = mailbox
        self.config = directory / "baresip"
        self.config.mkdir(exist_ok=True, mode=0o700)
        self.profile = load_json(directory / "account.json", {})
        self.history = load_json(directory / "recents.json", [])
        self.loop = GLib.MainLoop()
        self.bus_dir = None
        self.bus_process = self.sip_process = self.connection = None
        self.subscription = None
        self.owner_watch = None
        self.owner = None
        self.state = "Not configured"
        self.detail = ""
        self.call = {}
        self.recording = None
        self.transcription_config = directory / "transcription.json"
        self.transcription = {**DEFAULTS, **load_json(self.transcription_config, {})}
        self.transcript_process = None
        self.transcript_take = None
        self.transcript_status = ""
        self.transcript_error = False
        self.transcript_preview = None
        self.recording_root = recordings_directory()
        self.notice = ""
        self.ack = ""
        self.last_output = ""
        self.last_publish = 0

    def publish(self):
        public_profile = {k: v for k, v in self.profile.items() if k != "password"}
        public_api = {k: self.transcription[k] for k in ("endpoint", "model")}
        public_api["hasKey"] = bool(self.transcription["key"])
        output = json.dumps(dict(status=self.state, detail=self.detail, profile=public_profile,
                                 call=self.call, history=self.history, ack=self.ack,
                                 ready=bool(self.owner), notice=self.notice,
                                 recordings=self.list_recordings(), transcription=public_api,
                                 transcribing=self.transcript_take, transcriptStatus=self.transcript_status,
                                 transcriptError=self.transcript_error, transcriptPreview=self.transcript_preview))
        now = time.monotonic()
        if output != self.last_output or now - self.last_publish >= 3:
            print(output, flush=True)
            self.last_output = output
            self.last_publish = now

    def start_sip(self):
        self.stop_sip()
        self.state, self.detail = "Starting Baresip…", ""
        self.publish()
        try:
            config = self.config / "config"
            if not config.exists():
                atomic_write(config, f"""module_path {module_directory()}
sip_verify_server yes
call_max_calls 1
call_local_timeout 45
audio_player pulse,default
audio_source pulse,default
audio_alert pulse,default
module g711.so
module auconv.so
module auresamp.so
module pulse.so
module_app ctrl_dbus.so
module_app account.so
module_app menu.so
ctrl_dbus_use session
""")
            atomic_write(self.config / "accounts", account_line(self.profile))
            self.bus_dir = tempfile.TemporaryDirectory(prefix="voipy-")
            self.bus_process = subprocess.Popen(
                ["dbus-daemon", "--session", "--nofork", "--nopidfile", "--print-address=1",
                 "--address=unix:tmpdir=" + self.bus_dir.name], stdout=subprocess.PIPE,
                text=True, stderr=subprocess.DEVNULL)
            assert self.bus_process.stdout is not None
            with self.bus_process.stdout as stream:
                address = stream.readline().strip()
            self.connection = Gio.DBusConnection.new_for_address_sync(
                address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
                Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
            self.subscription = self.connection.signal_subscribe(
                BUS, BUS, "event", "/baresip", None, Gio.DBusSignalFlags.NONE, self.event)
            self.owner_watch = Gio.bus_watch_name_on_connection(
                self.connection, BUS, Gio.BusNameWatcherFlags.NONE,
                self.appeared, self.vanished)
            command = ["baresip", "-c", "-f", str(self.config.resolve())]
            if (PLUGIN_DIR / RECORD_MODULE).is_file():
                command += ["-m", RECORD_MODULE]
            self.sip_process = subprocess.Popen(
                command, cwd=PLUGIN_DIR, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": address})
            self.start_deadline = time.monotonic() + 8
        except (OSError, ValueError, GLib.Error):
            self.fail_start()

    def fail_start(self):
        self.stop_sip()
        self.state = "Baresip unavailable"
        self.detail = "Check that Baresip, its ctrl_dbus and pulse modules, and dbus-daemon are installed."
        self.publish()

    def stop_sip(self):
        if self.recording is not None:
            self.check_recording(stop=True, ended=True)
        self.owner = None
        self.call = {}
        if self.owner_watch is not None:
            Gio.bus_unwatch_name(self.owner_watch)
            self.owner_watch = None
        if self.connection is not None:
            if self.subscription is not None:
                self.connection.signal_unsubscribe(self.subscription)
                self.subscription = None
            try:
                self.connection.close_sync(None)
            except GLib.Error:
                pass
            self.connection = None
        stop_process(self.sip_process)
        stop_process(self.bus_process)
        self.sip_process = self.bus_process = None
        if self.bus_dir is not None:
            self.bus_dir.cleanup()
            self.bus_dir = None

    def appeared(self, connection, _name, owner):
        if connection == self.connection:
            self.owner = owner
            if self.state == "Starting Baresip…":
                self.state = "Registering…"
            self.publish()

    def vanished(self, connection, _name):
        if connection == self.connection and self.owner:
            self.fail_start()

    def event(self, connection, _sender, _path, _interface, _signal, payload):
        if connection != self.connection:
            return
        _, event_type, body = payload.unpack()
        try:
            event = json.loads(body)
        except ValueError:
            return
        if event_type == "REGISTER_OK":
            self.state, self.detail = "Registered", ""
        elif event_type == "REGISTER_FAIL":
            self.state, self.detail = "Registration failed", "Check the server, credentials and transport."
        elif event_type in STAGES and event.get("id"):
            identity = event["id"]
            if self.call.get("id", identity) != identity:
                return
            self.call.update(id=identity, stage=STAGES[event_type],
                             target=event.get("peeruri", "Unknown caller")[:256],
                             direction=event.get("direction", "outgoing"))
            if event_type == "CALL_ESTABLISHED":
                self.call["connected"] = True
        elif event_type == "CALL_CLOSED" and event.get("id") == self.call.get("id") and self.call:
            if self.recording is not None:
                self.check_recording(ended=True)
            target = self.call["target"]
            direction = self.call["direction"]
            outcome = "Completed" if self.call.get("connected") else (
                "Missed" if direction == "incoming" and not self.call.get("declined") else
                "Declined" if self.call.get("declined") else "Not connected")
            self.call = {}
            self.history = [dict(target=target, direction=direction, outcome=outcome,
                                 time=int(time.time())), *self.history[:29]]
            self.save_history()
        else:
            return
        self.publish()

    def save_history(self):
        try:
            atomic_write(self.directory / "recents.json", json.dumps(self.history))
        except OSError:
            self.detail = "Could not save call history."

    def invoke(self, command):
        if not self.owner or self.connection is None:
            raise ValueError("Baresip is not ready.")
        return self.connection.call_sync(self.owner, "/baresip", BUS, "invoke",
                                         GLib.Variant("(s)", (command,)), None,
                                         Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]

    def start_recording(self):
        if not (PLUGIN_DIR / RECORD_MODULE).is_file():
            raise ValueError("Recording module is not installed. See the Voipy README.")
        parent = self.recording_root
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            timestamp = time.strftime("%Y-%m-%d_%H-%M-%S")
            number = phone_number(self.call["target"])
            path = Path(tempfile.mkdtemp(prefix=f"{timestamp}_{number}_", dir=parent))
        except OSError as exc:
            raise ValueError("Could not create a folder in Downloads/voipy-recordings.") from exc
        try:
            response = self.invoke("voipy_record_start " + str(path)).strip()
            if response != "recording":
                raise ValueError("Could not start recording. Check the Voipy recording module.")
        except GLib.Error:
            # A timeout does not tell us whether Baresip executed the command.
            self.detail = "Could not confirm recording started. Press Stop recording to make sure it stops."
        except ValueError:
            path.rmdir()
            raise
        self.recording = path
        self.call["recording"] = True
        self.recording_check_at = time.monotonic() + 1
        self.notice = ""

    def check_recording(self, *, stop=False, ended=False):
        if self.recording is None:
            return
        self.recording_check_at = time.monotonic() + 1
        try:
            result = self.invoke("voipy_record_stop" if stop else "voipy_record_status").strip()
        except (ValueError, GLib.Error):
            result = "unknown"
        if result in ("saved", "partial", "empty", "error") or ended:
            self.report_recording(result)
        elif stop:
            self.detail = "Stop was not confirmed. Try again or end the call."

    def report_recording(self, result):
        path = self.recording
        self.recording = None
        self.call.pop("recording", None)
        if result in ("saved", "partial"):
            prefix = "Recording saved" if result == "saved" else "Partial recording saved"
            self.notice = f"{prefix}: {path.parent.name}/{path.name}"
            for name, _ in TRACKS:
                try:
                    (path / name).rename(path / f"{path.name}_{name}")
                except FileNotFoundError:
                    pass  # A partial recording may only have one track.
                except OSError:
                    self.detail = "Audio saved, but a WAV filename could not be updated."
        elif result in ("empty", "error"):
            try:
                path.rmdir()
            except OSError:
                pass
            self.detail = "No call audio could be saved."
        else:
            self.detail = "Could not confirm that the recording finished. Check Downloads/voipy-recordings."

    def list_recordings(self):
        try:
            folders = sorted(self.recording_root.iterdir(), reverse=True)
        except OSError:
            return []
        result = []
        for folder in folders:
            take = TAKE.fullmatch(folder.name)
            if folder != self.recording and take and tracks(folder):
                result.append(dict(id=folder.name, number=take["number"],
                                   transcript=(folder / "transcript.txt").is_file()))
                if len(result) == 20:
                    break
        return result

    def view_transcript(self, identity, *, external):
        if not TAKE.fullmatch(identity):
            raise ValueError("Choose a saved recording.")
        folder = self.recording_root / identity
        path = folder / "transcript.txt"
        if folder == self.recording or not tracks(folder) or path.is_symlink() or not path.is_file():
            raise ValueError("That transcript is no longer available.")
        try:
            if external:
                Gio.AppInfo.launch_default_for_uri(path.absolute().as_uri(), None)
            else:
                limit = 4000
                with path.open(encoding="utf-8", errors="replace") as stream:
                    text = stream.read(limit + 1)
                self.transcript_preview = dict(id=identity, text=text[:limit], truncated=len(text) > limit)
        except (OSError, GLib.Error) as exc:
            raise ValueError("Could not open the transcript.") from exc

    def start_transcript(self, request):
        if self.transcript_process is not None:
            raise ValueError("A transcription is already running.")
        identity, backend = request["take"], request["backend"]
        if not TAKE.fullmatch(identity) or backend not in ("local", "api"):
            raise ValueError("Choose a saved recording and transcription method.")
        folder = self.recording_root / identity
        if folder == self.recording or not tracks(folder):
            raise ValueError("That recording is not available.")
        if backend == "api" and (not self.transcription["endpoint"] or
                                 request.get("confirmedEndpoint") != self.transcription["endpoint"]):
            raise ValueError("Configure the API and confirm the upload first.")
        self.transcript_process = subprocess.Popen(
            [sys.executable, "-B", str(PLUGIN_DIR / "transcribe.py"), str(folder), backend,
             str(self.transcription_config)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        self.transcript_take = identity
        self.transcript_status = "Transcribing locally…" if backend == "local" else "Transcribing via API…"
        self.transcript_error = False

    def poll_transcript(self):
        job = self.transcript_process
        if job is None or job.poll() is None:
            return
        output, _ = job.communicate()
        self.transcript_error = job.returncode != 0
        self.transcript_status = (output.strip() or "Transcription failed.") if self.transcript_error else (
            f"Saved: {self.transcript_take}/transcript.txt")
        if not self.transcript_error and (self.transcript_preview or {}).get("id") == self.transcript_take:
            self.transcript_preview = None
        self.transcript_process = self.transcript_take = None
        self.publish()

    def perform(self, request):
        action = request["action"]
        if action in ("save", "retry"):
            if self.call:
                raise ValueError("End the current call before reconnecting.")
            if action == "save":
                profile = request["profile"]
                if not profile.get("password") and profile["user"] == self.profile.get("user") and profile["host"] == self.profile.get("host"):
                    profile["password"] = self.profile.get("password", "")
                account_line(profile)
                atomic_write(self.directory / "account.json", json.dumps(profile))
                self.profile = profile
            if self.profile:
                self.start_sip()
        elif action == "save_transcription":
            if self.transcript_process is not None:
                raise ValueError("Wait for the current transcription to finish.")
            options = request["settings"]
            key = options["key"]
            if options.get("clearKey"):
                key = ""
            elif not key and options["endpoint"].strip().rstrip("/") == self.transcription["endpoint"]:
                key = self.transcription["key"]
            settings = api_settings(dict(endpoint=options["endpoint"], model=options["model"], key=key))
            atomic_write(self.transcription_config, json.dumps(settings))
            self.transcription = settings
            self.transcript_status = "Transcription settings saved."
            self.transcript_error = False
        elif action == "transcribe":
            self.start_transcript(request)
        elif action in ("preview_transcript", "open_transcript"):
            if action == "preview_transcript":
                self.transcript_preview = None
            self.view_transcript(request["take"], external=action == "open_transcript")
        elif action == "clear":
            self.history = []
            self.save_history()
        elif action == "dial":
            target = request["target"].strip()
            if self.call or self.state != "Registered":
                raise ValueError("Register your account before dialing, and only place one call at a time.")
            if len(target) > 256 or not re.fullmatch(TARGET, target):
                raise ValueError("Enter a phone number, extension, or SIP address.")
            response = self.invoke("dial " + target)

            if not response.strip().startswith("call uri:") or "failed" in response:
                raise ValueError("Baresip could not place the call.")
        elif action in ("accept", "hangup", "mute", "dtmf", "record"):
            if not self.call or request.get("callId") != self.call["id"]:
                raise ValueError("That call has already ended.")
            if action == "record":
                if self.recording is not None:
                    self.check_recording(stop=True)
                elif self.call.get("connected"):
                    self.start_recording()
                else:
                    raise ValueError("Wait for the call to connect before recording.")
            elif action == "hangup":
                if self.call["stage"] == "Incoming call":
                    self.call["declined"] = True
                self.invoke("hangup")
            elif action == "accept" and self.call["stage"] == "Incoming call":
                self.invoke("accept")
            elif action == "mute" and self.call.get("connected"):
                muted = not self.call.get("muted")
                response = self.invoke("mute " + ("yes" if muted else "no"))
                if ("call muted" if muted else "call un-muted") not in response:
                    raise ValueError("Baresip could not change microphone mute.")
                self.call["muted"] = muted
            elif action == "dtmf" and self.call.get("connected") and re.fullmatch(r"[0-9*#]", request.get("digit", "")):
                self.invoke("sndcode " + request["digit"])
        else:
            raise ValueError("Unknown phone action.")

    def poll(self):
        self.poll_transcript()
        if self.sip_process is not None and (self.sip_process.poll() is not None or
                (not self.owner and time.monotonic() > self.start_deadline)):
            self.fail_start()
        if self.mailbox.exists():
            request = load_json(self.mailbox, {})
            self.mailbox.unlink(missing_ok=True)
            if isinstance(request, dict) and "id" in request:
                self.detail = ""
                try:
                    self.perform(request)
                except (KeyError, TypeError, OSError, GLib.Error):
                    self.detail = "Could not complete the phone action."
                except ValueError as exc:
                    self.detail = str(exc)
                self.ack = request["id"]
                self.publish()
        if self.recording is not None and time.monotonic() >= self.recording_check_at:
            self.check_recording()
            self.publish()
        if time.monotonic() - self.last_publish >= 3:
            self.publish()
        return GLib.SOURCE_CONTINUE

    def run(self):
        self.mailbox.unlink(missing_ok=True)
        try:
            from gi.repository import GLibUnix
            signal_add = GLibUnix.signal_add
        except ImportError:
            signal_add = GLib.unix_signal_add
        signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.loop.quit)
        signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.loop.quit)
        try:
            if self.profile:
                self.start_sip()
            self.publish()
            GLib.timeout_add(125, self.poll)
            self.loop.run()
        finally:
            self.mailbox.unlink(missing_ok=True)
            if self.transcript_process is not None:
                job = self.transcript_process
                try:
                    os.killpg(job.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    job.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(job.pid, signal.SIGKILL)
                    job.communicate()
            self.stop_sip()


if __name__ == "__main__":
    os.umask(0o077)
    directory, mailbox = map(Path, sys.argv[1:])
    with (directory / "bridge.lock").open("a") as lock:
        # A hot reload starts the new stream while the old child is still exiting.
        fcntl.flock(lock, fcntl.LOCK_EX)
        Bridge(directory, mailbox).run()
