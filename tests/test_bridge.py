import json
import os
import re
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from contextlib import ExitStack
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[1] / "voipy" / "bridge.py"


class BridgeTest(unittest.TestCase):
    def test_registration_call_controls_and_history(self):
        self.run_call_test()

    @unittest.skipUnless(BRIDGE.with_name("voipy_record.so").is_file(), "Build the recording module first")
    def test_two_way_recording_manual_stop_and_hangup(self):
        self.run_call_test(record=True)

    def run_call_test(self, record=False):
        with ExitStack() as stack:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            peer = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            # Baresip excludes loopback when choosing a local media interface.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                try:
                    route.connect(("192.0.2.1", 9))  # Route lookup only; no packet is sent.
                except OSError:
                    self.skipTest("No routable IPv4 interface for the local SIP test")
                address = route.getsockname()[0]
            peer.bind((address, 0))
            peer.settimeout(4)
            port = peer.getsockname()[1]
            mailbox = directory / "request.json"

            env = dict(os.environ)
            if record:
                from importlib.util import module_from_spec, spec_from_file_location

                spec = spec_from_file_location("voipy_bridge", BRIDGE)
                bridge = module_from_spec(spec)
                sys.path.insert(0, str(BRIDGE.parent))
                try:
                    spec.loader.exec_module(bridge)
                finally:
                    sys.path.pop(0)
                modules = bridge.module_directory()
                if not (modules / "ausine.so").is_file():
                    self.skipTest("Baresip ausine module is needed for deterministic audio")
                config = directory / "baresip"
                config.mkdir()
                (config / "config").write_text(f"""module_path {modules}
call_max_calls 1
audio_source ausine,440
module ausine.so
module g711.so
module_app ctrl_dbus.so
module_app account.so
module_app menu.so
ctrl_dbus_use session
""")
                xdg = directory / "xdg-user-dir"
                xdg.write_text("#!/bin/sh\nprintf '%s\\n' \"$VOIPY_TEST_DOWNLOADS\"\n")
                xdg.chmod(0o700)
                # Include spaces to verify that the D-Bus command preserves the path.
                downloads = directory / "Test Downloads"
                env.update(PATH=f"{directory}:{env['PATH']}", VOIPY_TEST_DOWNLOADS=str(downloads))
                rtp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                rtp.bind((address, 0))
                rtp.settimeout(4)

            process = stack.enter_context(subprocess.Popen(
                [sys.executable, "-B", str(BRIDGE), str(directory), str(mailbox)],
                stdout=subprocess.PIPE, env=env))
            stack.callback(self.stop, process)
            selector = stack.enter_context(selectors.DefaultSelector())
            assert process.stdout is not None
            output_fd = process.stdout.fileno()
            selector.register(output_fd, selectors.EVENT_READ)
            buffer = b""

            def wait_state(predicate):
                nonlocal buffer
                deadline = time.monotonic() + 10
                last = None
                while time.monotonic() < deadline:
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        last = json.loads(line)
                        if predicate(last):
                            return last
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    chunk = os.read(output_fd, 65536)
                    if not chunk:
                        self.fail(f"Bridge exited with status {process.poll()}")
                    buffer += chunk
                self.fail(f"Expected a new bridge state; last received: {last}")

            def request(identity, action, **fields):
                temporary = mailbox.with_suffix(".tmp")
                temporary.write_text(json.dumps({"id": identity, "action": action, **fields}))
                temporary.replace(mailbox)

            self.assertEqual(wait_state(lambda _: True)["status"], "Not configured")
            request("1", "save", profile=dict(user="alice", host=f"{address}:{port}",
                                             auth="", transport="udp", password="test-secret"))
            wait_state(lambda state: state["ready"])
            data, client = peer.recvfrom(65536)
            register = data.decode()
            self.assertTrue(register.startswith("REGISTER "), register)
            headers = dict(line.split(":", 1) for line in register.splitlines()[1:] if ":" in line)
            peer.sendto(("SIP/2.0 200 OK\r\n" + "".join(
                f"{name}:{headers[name]}\r\n" for name in ("Via", "From", "Call-ID", "CSeq", "Contact"))
                + f"To:{headers['To']};tag=registrar\r\nContent-Length: 0\r\n\r\n").encode(), client)
            registered = wait_state(lambda state: state["status"] == "Registered" and state["ready"])
            self.assertEqual(registered["ack"], "1")
            self.assertNotIn("password", registered["profile"])
            self.assertEqual((directory / "account.json").stat().st_mode & 0o777, 0o600)

            request("2", "dial", target="555\nquit")
            self.assertIn("Enter a phone number", wait_state(lambda state: state["ack"] == "2")["detail"])

            # Baresip lists routable local interfaces, not the loopback interface, for media.
            sdp = (f"v=0\r\no=peer 1 1 IN IP4 {client[0]}\r\ns=Local test\r\nc=IN IP4 {client[0]}\r\n"
                   "t=0 0\r\nm=audio 40500 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")
            peer.sendto((f"INVITE sip:alice@{address}:{client[1]} SIP/2.0\r\n"
                         f"Via: SIP/2.0/UDP {address}:{port};branch=z9hG4bK-voipy-test\r\n"
                         f"From: <sip:bob@{address}:{port}>;tag=caller\r\n"
                         f"To: <sip:alice@{address}:{port}>\r\n"
                         "Call-ID: voipy-test-call\r\nCSeq: 1 INVITE\r\nMax-Forwards: 70\r\n"
                         f"Contact: <sip:bob@{address}:{port}>\r\nContent-Type: application/sdp\r\n"
                         f"Content-Length: {len(sdp)}\r\n\r\n{sdp}").encode(), client)
            incoming = wait_state(lambda state: state["call"].get("stage") == "Incoming call")
            request("3", "hangup", callId=incoming["call"]["id"])
            ended = wait_state(lambda state: state["ack"] == "3" and not state["call"])
            self.assertEqual(ended["history"][0]["outcome"], "Declined")
            self.assertEqual(json.loads((directory / "recents.json").read_text()), ended["history"])
            target = f"sip:{'+12025550142' if record else 'bob'}@{address}:{port}"
            request("4", "dial", target=target)
            calling = wait_state(lambda state: state["call"].get("stage") == "Calling…")
            self.assertEqual(calling["call"]["direction"], "outgoing")
            while True:
                wire, _ = peer.recvfrom(65536)
                if wire.startswith(b"INVITE "):
                    self.assertIn(target.encode(), wire.splitlines()[0])
                    break
            if record:
                invite = wire.decode()
                headers = dict(line.split(":", 1) for line in invite.split("\r\n\r\n", 1)[0].splitlines()[1:])
                media_port = int(re.search(r"^m=audio (\d+) ", invite, re.MULTILINE)[1])
                sdp = (f"v=0\r\no=peer 2 2 IN IP4 {address}\r\ns=Local test\r\nc=IN IP4 {address}\r\n"
                       f"t=0 0\r\nm=audio {rtp.getsockname()[1]} RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")
                peer.sendto(("SIP/2.0 200 OK\r\n" + "".join(
                    f"{name}:{headers[name]}\r\n" for name in ("Via", "From", "Call-ID", "CSeq"))
                    + f"To:{headers['To']};tag=callee\r\nContact: <sip:bob@{address}:{port}>\r\n"
                    + f"Content-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n\r\n{sdp}").encode(), client)
                connected = wait_state(lambda state: state["call"].get("connected"))
                call_id = connected["call"]["id"]
                self.assertTrue(rtp.recv(2048), "Baresip should send ausine audio")
                sequence = 0

                def send_audio():
                    nonlocal sequence
                    for _ in range(25):
                        packet = struct.pack("!BBHII", 0x80, 0, sequence, sequence * 160, 1234)
                        rtp.sendto(packet + bytes([0xA0, 0x26]) * 80, (address, media_port))
                        sequence += 1
                        time.sleep(0.02)

                send_audio()
                recordings = downloads / "voipy-recordings"
                self.assertFalse(recordings.exists())
                for take in (1, 2):
                    start = f"start-{take}"
                    request(start, "record", callId=call_id)
                    state = wait_state(lambda state: state["ack"] == start)
                    self.assertTrue(state["call"].get("recording"), state)
                    send_audio()
                    stop = f"stop-{take}"
                    request(stop, "record" if take == 1 else "hangup", callId=call_id)
                    state = wait_state(lambda state: state["ack"] == stop and not state["call"].get("recording"))
                    self.assertEqual(bool(state["call"].get("connected")), take == 1, state)
                    self.assertTrue(state["notice"].startswith("Recording saved:"), state)
                    folder = downloads / state["notice"].partition(": ")[2]
                    self.assertEqual(folder.parent, recordings)
                    self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
                    self.assertRegex(folder.name, r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d_\+12025550142_[a-z0-9_]{8}$")
                    self.assertEqual(state["recordings"][0]["number"], "+12025550142")
                    self.assertEqual(sorted(p.name for p in folder.iterdir()),
                                     [f"{folder.name}_local.wav", f"{folder.name}_remote.wav"])
                    for wav in folder.iterdir():
                        self.assertEqual(wav.stat().st_mode & 0o777, 0o600)
                        with wave.open(str(wav)) as audio:
                            self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()), (8000, 1, 2))
                            self.assertGreater(audio.getnframes(), 1000)
                            self.assertGreater(len(set(audio.readframes(audio.getnframes()))), 2)
                self.assertEqual(len(list(recordings.iterdir())), 2)
                ended = state
                transcript = "You\n\nHello there.\n"
                (folder / "transcript.txt").write_text(transcript)
                request("preview", "preview_transcript", take=folder.name)
                preview = wait_state(lambda state: state["ack"] == "preview")
                self.assertEqual(preview["transcriptPreview"], dict(id=folder.name, text=transcript, truncated=False))
                request("invalid-preview", "preview_transcript", take="../")
                invalid = wait_state(lambda state: state["ack"] == "invalid-preview")
                self.assertIsNone(invalid["transcriptPreview"])
                self.assertIn("Choose a saved recording", invalid["detail"])
            else:
                request("5", "hangup", callId=calling["call"]["id"])
                ended = wait_state(lambda state: state["ack"] == "5" and not state["call"])
            self.assertEqual(ended["history"][0]["direction"], "outgoing")
            request("6", "clear")
            self.assertEqual(wait_state(lambda state: state["ack"] == "6")["history"], [])

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    unittest.main()
