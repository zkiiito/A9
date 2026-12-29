import io
import unittest
import warnings
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import a9_proto as P
import a9_wifi_config as W


class WifiConfigTests(unittest.TestCase):
    def setUp(self):
        prekey = patch.object(P, "_PREKEY", b"synthetic-prekey")
        prekey.start()
        self.addCleanup(prekey.stop)
        self.output = io.StringIO()
        stdout = redirect_stdout(self.output)
        stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)

    def test_authentication_and_scan_over_control_frames(self):
        sock = Mock()
        heartbeat = P.build_ctrl(40, P.CMD_PING, P.pb_varint_field(1, 123))
        sock.recv.side_effect = [
            P.build_ctrl(3, P.CMD_LANAUTH, P.pb_field_bytes(1, b"x" * 32), flag=0x0D),
            heartbeat,
            TimeoutError(),
            P.build_ctrl(4, W.WIFI_SCAN, flag=0x0D)
            + P.build_ctrl(5, W.WIFI_GET, flag=0x0D)
            + P.build_ctrl(5, W.WIFI_SCAN, P.pb_field_bytes(2, b"example"), flag=0x0D),
        ]
        session = W.Session(sock, 2)
        session.authenticate(b"dummy-did", b"dummy-secret")
        self.assertEqual(P.pb_parse(session.request(W.WIFI_SCAN)), {2: [b"example"]})
        frames = [next(P.iter_pprpc(call.args[0]))[2] for call in sock.sendall.call_args_list]
        auth, hello, pong, scan = map(P.ctrl_exhdr, frames)
        self.assertEqual(auth[:3], (P.CMD_LANAUTH, 3, 0))
        self.assertEqual(P.pb_parse(P.ctrl_decrypt(*auth)),
                         {2: [b"dummy-did"], 3: [b"dummy-secret"]})
        self.assertEqual(hello[:3], (P.CMD_HELLO, 4, 0))
        self.assertEqual(pong[:3], (P.CMD_PING, 40, 1))
        pong_fields = P.pb_parse(P.ctrl_decrypt(*pong))
        self.assertEqual(pong_fields[1], [123])
        self.assertEqual(pong_fields[2], [P.HB_CONST])
        self.assertEqual(scan, (W.WIFI_SCAN, 5, 0, b""))
        self.assertEqual(sock.settimeout.call_args_list[-2].args, (2,))

    def test_bad_auth_key_stops_before_sync(self):
        sock = Mock()
        sock.recv.return_value = P.build_ctrl(
            3, P.CMD_LANAUTH, P.pb_field_bytes(1, b"short"), flag=0x0D
        )
        with self.assertRaisesRegex(W.CameraError, "valid session key"):
            W.Session(sock, 2).authenticate(b"dummy-did", b"dummy-secret")
        sock.sendall.assert_called_once()

    def test_set_accepts_empty_success_reply(self):
        sock = Mock()
        sock.recv.return_value = P.build_ctrl(3, W.WIFI_SET, flag=0x0D)
        W.set_wifi(W.Session(sock, 2), b"")
        self.assertIn("acknowledged (status 0)", self.output.getvalue())

    def test_set_distinguishes_rejection_from_ambiguous_result(self):
        reply_header = P.enc_varint(3) + P.enc_varint(W.WIFI_SET) + b"\x0d"
        rejected = reply_header + P.enc_varint(19)
        with self.assertRaisesRegex(W.CameraError, "returned status 19"):
            self.run_set_with_body(rejected)

        for body in (b"\x03", reply_header, reply_header + b"\x00\x01"):
            with self.subTest(body=body):
                with self.assertRaisesRegex(W.CameraError, "acknowledgement was not confirmed"):
                    self.run_set_with_body(body)
        self.assertNotIn("acknowledged (status 0)", self.output.getvalue())

    def run_set_with_body(self, body):
        sock = Mock()
        sock.recv.return_value = b"\x48" + P.enc_varint(len(body)) + body
        W.set_wifi(W.Session(sock, 2), b"")

    def test_set_has_no_retry_after_disconnect_timeout_or_interrupt(self):
        for result in (b"", TimeoutError(), KeyboardInterrupt()):
            with self.subTest(result=result):
                sock = Mock()
                sock.recv.side_effect = [result]
                with self.assertRaisesRegex(W.CameraError, "acknowledgement was not confirmed"):
                    W.set_wifi(W.Session(sock, 2), b"")
                sock.sendall.assert_called_once()

    def test_get_output_excludes_other_fields_and_control_characters(self):
        W.show_get(P.pb_field_bytes(2, b"example")
                   + P.pb_field_bytes(2, b"\x1b[2J")
                   + P.pb_field_bytes(3, b"dummy-passphrase"))
        self.assertEqual(self.output.getvalue(), "Stored SSID: 'example'\n")

    def test_get_reports_empty_camera_response(self):
        W.show_get(b"")
        self.assertIn("empty response payload", self.output.getvalue())

    def test_scan_output_handles_mixed_entries(self):
        W.show_scan(P.pb_field_bytes(2, b"example")
                    + P.pb_field_bytes(2, P.pb_field_bytes(2, b"nested"))
                    + P.pb_varint_field(2, 4)
                    + P.pb_field_bytes(2, b"\xff"))
        output = self.output.getvalue()
        self.assertIn("4 entries", output)
        self.assertIn("1: 'example'", output)
        self.assertIn("2: f2='nested'", output)
        self.assertIn("3: unexpected non-byte entry", output)
        self.assertIn("4: no readable strings", output)

    def test_set_encodes_utf8_and_accepts_hex_key(self):
        for password in ("ø" * 4, "a0" * 32):
            with self.subTest(password=password):
                with patch("builtins.input", side_effect=["é" * 16, "YES"]), \
                     patch.object(W.getpass, "getpass", side_effect=[password, password]):
                    payload = W.ask_wifi("192.0.2.1")
                self.assertEqual(P.pb_parse(payload),
                                 {2: [("é" * 16).encode()], 3: [password.encode()]})
                self.assertNotIn(password, self.output.getvalue())

    def test_rejects_bad_input_and_cancellation(self):
        cases = [
            (["é" * 17], [], "SSID must be"),
            (["example"], ["dummy-passphrase", "different"], "do not match"),
            (["example"], ["é" * 3] * 2, "Expected a WPA"),
            (["example"], ["g" * 64] * 2, "Expected a WPA"),
            (["example"], ["dummy\x00passphrase"] * 2, "contain NUL"),
            (["example", "no"], ["dummy-passphrase"] * 2, "Cancelled"),
        ]
        for answers, passwords, error in cases:
            with self.subTest(error=error):
                with patch("builtins.input", side_effect=answers), \
                     patch.object(W.getpass, "getpass", side_effect=passwords):
                    with self.assertRaisesRegex(W.CameraError, error):
                        W.ask_wifi("192.0.2.1")

    def test_set_fails_before_fallback_can_echo(self):
        def warn_then_echo(_prompt):
            warnings.warn("cannot hide input", W.getpass.GetPassWarning)
            self.fail("Password input fallback should be blocked")

        with patch("builtins.input", return_value="example"), \
             patch.object(W.getpass, "getpass", side_effect=warn_then_echo):
            with self.assertRaisesRegex(W.CameraError, "terminal with hidden input"):
                W.ask_wifi("192.0.2.1")

    def test_malformed_or_mismatched_config_never_connects(self):
        config = {"ip": "192.0.2.1", "did": "dummy-did", "secret": "dummy-secret"}
        cases = [
            (None, [], "configuration JSON object"),
            ([], [], "configuration JSON object"),
            ({"ip": "192.0.2.1"}, [], "IP, DID and secret"),
            (dict(config, ip="invalid"), [], "valid IPv4"),
            (config, ["--ip", "192.0.2.2"], "does not match"),
        ]
        for saved, args, error in cases:
            with self.subTest(error=error):
                with patch.object(W.D, "load_config", return_value=saved), \
                     patch.object(W.socket, "create_connection") as connect:
                    with self.assertRaisesRegex(W.CameraError, error):
                        W.main(["scan"] + args)
                    connect.assert_not_called()

    def test_cli_dispatches_actions_using_the_saved_camera(self):
        config = {"ip": "192.0.2.1", "did": "dummy-did", "secret": "dummy-secret"}
        for action, command in (("get", W.WIFI_GET), ("scan", W.WIFI_SCAN), ("set", W.WIFI_SET)):
            with self.subTest(action=action):
                with patch.object(W.D, "load_config", return_value=config) as load, \
                     patch.object(W.socket, "create_connection") as connect, \
                     patch.object(W, "Session") as session_type, \
                     patch.object(W, "ask_wifi", return_value=b"synthetic") as ask:
                    session = session_type.return_value
                    session.request.return_value = b""
                    W.main([action, "--config", "test-camera.json", "--timeout", "2"])
                    load.assert_called_once_with("test-camera.json")
                    connect.assert_called_once_with(("192.0.2.1", P.PORT), timeout=2)
                    session.authenticate.assert_called_once_with(b"dummy-did", b"dummy-secret")
                    if action == "set":
                        ask.assert_called_once_with("192.0.2.1")
                        session.request.assert_called_once_with(command, b"synthetic")
                    else:
                        ask.assert_not_called()
                        session.request.assert_called_once_with(command)


if __name__ == "__main__":
    unittest.main()
