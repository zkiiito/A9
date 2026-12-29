#!/usr/bin/env python3
# The Wi-Fi provisioning code and its regression tests were generated entirely by AI.

"""Configure Wi-Fi over a local camera control session.

Hardware testing covers a Linklemo HA10 (INNO-IPC-48N-V2.2, firmware
3.00.37.03_241209). Scan and set worked. WifiGet returned success with
an empty response payload.
WifiSet changes the saved network and may disconnect the camera's AP.
"""
import argparse
import getpass
import ipaddress
import re
import socket
import sys
import time
import warnings
from pathlib import Path

import a9_proto as P
import a9_discover as D

# Command IDs and payload fields are documented by Yeti47/cheap-shot.
WIFI_SCAN = 2601
WIFI_SET = 2602
WIFI_GET = 2603


class CameraError(Exception):
    pass


class ProtocolError(CameraError):
    pass


def reply_status(body):
    """Read the status from a validated CTRL reply header."""
    _, pos = P.dec_varint(body, 0)
    _, pos = P.dec_varint(body, pos)
    status, _ = P.dec_varint(body, pos + 1)
    return status


class Session:
    def __init__(self, sock, timeout):
        self.sock = sock
        self.reader = P.FrameReader(sock)
        self.timeout = timeout
        self.seq = 3

    def send(self, command, payload=b""):
        seq = self.seq
        # FrameReader leaves its most recent read timeout on the socket.
        self.sock.settimeout(self.timeout)
        self.sock.sendall(P.build_ctrl(seq, command, payload))
        self.seq += 1
        return seq

    def heartbeat(self, cmd, seq, rpc, ct, deadline):
        if rpc != 0:
            return
        if cmd == P.CMD_PING:
            pt = P.ctrl_decrypt(cmd, seq, rpc, ct) if ct else b""
            if pt is None:
                raise ProtocolError("Invalid heartbeat payload")
            echo = P.pb_parse(pt).get(1, [0])[0] if pt else 0
            if not isinstance(echo, int):
                raise ProtocolError("Invalid heartbeat echo")
            payload = (P.pb_varint_field(1, echo)
                       + P.pb_varint_field(2, P.HB_CONST)
                       + P.pb_varint_field(3, int(time.time() * 1000)))
        elif cmd == P.CMD_HELLO:
            payload = P.pb_varint_field(1, 1)
        else:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Camera response deadline expired")
        self.sock.settimeout(remaining)
        self.sock.sendall(P.build_ctrl(seq, cmd, payload, flag=0x0D))

    def receive(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("No matching response before timeout")
            mt, _, body = self.reader.next_frame(timeout=remaining)
            if mt != 4:
                continue
            try:
                cmd, seq, rpc, ct = P.ctrl_exhdr(body)
            except (ValueError, IndexError):
                raise ProtocolError("Malformed camera control frame") from None
            self.heartbeat(cmd, seq, rpc, ct, deadline)
            return cmd, seq, rpc, ct, body

    def request(self, cmd, payload=b""):
        seq = self.send(cmd, payload)
        deadline = time.monotonic() + self.timeout
        while True:
            rcmd, rseq, rpc, ct, body = self.receive(deadline)
            if (rcmd, rseq, rpc) != (cmd, seq, 1):
                continue
            status = reply_status(body)
            if status != 0:
                raise CameraError(f"Command {cmd} returned status {status}")
            pt = P.ctrl_decrypt(cmd, seq, rpc, ct) if ct else b""
            if pt is None:
                raise ProtocolError("Invalid camera reply payload")
            return pt

    def authenticate(self, did, secret):
        pt = self.request(P.CMD_LANAUTH,
                          P.pb_field_bytes(2, did) + P.pb_field_bytes(3, secret))
        fields = P.pb_parse(pt) if pt else {}
        key = fields.get(1, [None])[0]
        if not isinstance(key, bytes) or len(key) != 32:
            raise CameraError("LanAuth did not return a valid session key")
        print("[*] LanAuth OK", flush=True)
        self.send(P.CMD_HELLO, P.pb_varint_field(1, 1))
        # Match the short post-authentication pump used by a9_live_snapshot.py.
        end = time.monotonic() + 0.4
        try:
            while time.monotonic() < end:
                self.receive(end)
        except TimeoutError:
            pass


def text_value(raw):
    if not isinstance(raw, bytes):
        return None
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return value if all(c.isprintable() for c in value) else None


def show_get(pt):
    if not pt:
        print("WifiGet acknowledged. The camera returned an empty response payload.")
        return
    fields = P.pb_parse(pt)
    # Only display the documented SSID field.
    names = [text_value(v) for v in fields.get(2, [])]
    names = [n for n in names if n is not None]
    if names:
        for name in names:
            print("Stored SSID:", repr(name))
    else:
        print("WifiGet acknowledged. The response has no readable SSID in field 2.")


def show_scan(pt):
    fields = P.pb_parse(pt) if pt else {}
    entries = fields.get(2, [])
    print(f"Scan response: {len(entries)} entries in field 2")
    for idx, raw in enumerate(entries, 1):
        direct = text_value(raw)
        if direct:
            print(f"  {idx}: {direct!r}")
            continue
        if not isinstance(raw, bytes):
            print(f"  {idx}: unexpected non-byte entry")
            continue
        nested = P.pb_parse(raw)
        # The nested layout varies; label candidate strings rather than guessing
        # SSID/RSSI/other meanings. Never dump a raw response.
        candidates = []
        for field, values in nested.items():
            for value in values:
                candidate = text_value(value)
                if candidate:
                    candidates.append(f"f{field}={candidate!r}")
        print(f"  {idx}: " + (", ".join(candidates) or "no readable strings"))


def ask_wifi(ip):
    ssid = input("Target 2.4 GHz IoT SSID: ")
    sb = ssid.encode("utf-8")
    if not 1 <= len(sb) <= 32 or "\x00" in ssid:
        raise CameraError("SSID must be 1–32 UTF-8 bytes and contain no NUL")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Wi-Fi passphrase: ")
            repeated = getpass.getpass("Repeat Wi-Fi passphrase: ")
    except getpass.GetPassWarning:
        raise CameraError("A terminal with hidden input is required for WifiSet") from None
    if password != repeated:
        raise CameraError("Passphrases do not match")
    pb = password.encode("utf-8")
    if not (8 <= len(pb) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", password)):
        raise CameraError("Expected a WPA/WPA2 passphrase (8–63 UTF-8 bytes) or 64 hex digits")
    if "\x00" in password:
        raise CameraError("Passphrase cannot contain NUL")
    print(f"Configure camera {ip} for SSID {ssid!r}. The camera may disconnect.")
    if input("Type YES to send WifiSet: ") != "YES":
        raise CameraError("Cancelled; nothing sent")
    # Channel 0 is the protobuf default.
    return P.pb_field_bytes(2, sb) + P.pb_field_bytes(3, pb)


def load_camera(path, requested_ip):
    config = D.load_config(path)
    if not isinstance(config, dict):
        raise CameraError("A readable camera configuration JSON object is required")
    ip, did, secret = (config.get(field) for field in ("ip", "did", "secret"))
    if not all(isinstance(value, str) and value for value in (ip, did, secret)):
        raise CameraError("Camera configuration requires an IP, DID and secret")
    try:
        ip = ipaddress.IPv4Address(ip)
    except ValueError:
        raise CameraError("Camera configuration requires a valid IPv4 address") from None
    if requested_ip is not None and requested_ip != ip:
        raise CameraError("--ip does not match the saved camera address")
    try:
        return str(ip), did.encode("utf-8"), secret.encode("utf-8")
    except UnicodeEncodeError:
        raise CameraError("Camera credentials must be valid UTF-8") from None


def set_wifi(session, payload):
    print("[*] Sending WifiSet", flush=True)
    try:
        session.request(WIFI_SET, payload)
    except (OSError, EOFError, ProtocolError, KeyboardInterrupt):
        raise CameraError(
            "WifiSet acknowledgement was not confirmed. The camera may already be "
            "switching networks. Check its address and AP presence before retrying."
        ) from None
    print("[*] WifiSet acknowledged (status 0). Verify that the camera joins the target network.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("get", "scan", "set"))
    parser.add_argument("--ip", type=ipaddress.IPv4Address,
                        help="require this IPv4 address to match the saved camera address")
    parser.add_argument("--config", default=Path(__file__).with_name(D.CONFIG_DEFAULT),
                        help="path to the saved camera config (default: a9_camera.json next to this script)")
    parser.add_argument("--timeout", type=float, default=20,
                        help="socket and reply timeout in seconds (default: 20)")
    a = parser.parse_args(argv)
    if not 0 < a.timeout <= 120:
        parser.error("--timeout must be in (0, 120]")
    ip, did, secret = load_camera(a.config, a.ip)
    try:
        payload = ask_wifi(ip) if a.action == "set" else b""
    except EOFError:
        raise CameraError("Input ended before WifiSet was sent") from None
    except UnicodeEncodeError:
        raise CameraError("Wi-Fi input must be valid UTF-8") from None

    print(f"[*] Connecting to {ip}:{P.PORT}", flush=True)
    try:
        with socket.create_connection((ip, P.PORT), timeout=a.timeout) as sock:
            session = Session(sock, a.timeout)
            session.authenticate(did, secret)
            if a.action == "get":
                show_get(session.request(WIFI_GET))
            elif a.action == "scan":
                show_scan(session.request(WIFI_SCAN))
            else:
                set_wifi(session, payload)
    except (EOFError, OSError) as exc:
        raise CameraError(f"Camera connection failed ({type(exc).__name__}). "
                          "If another camera client is running, stop it and wait "
                          "several seconds before retrying.") from None


if __name__ == "__main__":
    try:
        main()
    except CameraError as exc:
        sys.exit(f"[!] {exc}")
    except KeyboardInterrupt:
        sys.exit("\n[!] Cancelled")
