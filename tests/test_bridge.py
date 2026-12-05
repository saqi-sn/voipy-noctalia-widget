import json
import os
import selectors
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[1] / "voipy" / "bridge.py"


class BridgeTest(unittest.TestCase):
    def test_registration_call_controls_and_history(self):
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

            process = stack.enter_context(subprocess.Popen(
                [sys.executable, "-B", str(BRIDGE), str(directory), str(mailbox)], stdout=subprocess.PIPE))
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
            request("4", "dial", target=f"sip:bob@{address}:{port}")
            calling = wait_state(lambda state: state["call"].get("stage") == "Calling…")
            self.assertEqual(calling["call"]["direction"], "outgoing")
            while True:
                wire, _ = peer.recvfrom(65536)
                if wire.startswith(b"INVITE "):
                    self.assertIn(f"sip:bob@{address}:{port}".encode(), wire.splitlines()[0])
                    break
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
