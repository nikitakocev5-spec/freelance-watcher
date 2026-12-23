"""Zero-token local watcher for Kwork & FL.ru new messages/orders.

Supports two sanctioned zero-LLM-token monitoring modes:
  1) `--mode cdp`  : Connects to the user's local Google Chrome `DevToolsActivePort`
                     (enabled via `chrome://inspect/#remote-debugging`) and polls only
                     the unread/order badge counts on open Kwork & FL.ru tabs.
  2) `--mode imap` : Connects via IMAP SSL (app password in env `WATCHER_IMAP_PASS`)
                     and watches for unseen notification emails from `kwork.ru` / `fl.ru`.

Exits with code 0 and prints a JSON event ONLY when a real new message or order arrives,
so an AI agent waiting on this background task spends 0 tokens while idle.
"""

from __future__ import annotations

import argparse
import base64
import email
import imaplib
import json
import os
import pathlib
import re
import socket
import struct
import sys
import time
import urllib.request
from email.header import decode_header
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CDP_PORT_FILE = pathlib.Path(
    os.environ.get("LOCALAPPDATA", ""),
    "Google",
    "Chrome",
    "User Data",
    "DevToolsActivePort",
)


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket client over localhost (stdlib only, zero pip deps)
# ---------------------------------------------------------------------------
class LocalWebSocket:
    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        m = re.match(r"^ws://([^/:]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Unsupported WebSocket URL: {ws_url}")
        host, port_s, path = m.group(1), m.group(2), m.group(3)
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("Refusing non-loopback CDP host")
        self.sock = socket.create_connection((host, int(port_s)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port_s}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake failed")
            buf += chunk
        status_line = buf.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")
        self._buf = buf.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("WebSocket close frame")
            if opcode == 0x9:  # ping -> pong
                continue
            if opcode == 0x1:
                return payload.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def cdp_eval(ws_url: str, expression: str) -> Any:
    ws = LocalWebSocket(ws_url)
    try:
        ws.send_text(
            json.dumps(
                {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {"expression": expression, "returnByValue": True},
                }
            )
        )
        while True:
            msg = json.loads(ws.recv_text())
            if msg.get("id") == 1:
                return msg.get("result", {}).get("result", {}).get("value")
    finally:
        ws.close()


# ---------------------------------------------------------------------------
# Badge inspection expressions (read-only DOM queries on Kwork & FL.ru)
# ---------------------------------------------------------------------------
KWORK_BADGE_JS = r"""(() => {
  const num = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return 0;
    const m = (el.textContent || '').match(/\d+/);
    return m ? parseInt(m[0], 10) : 0;
  };
  return {
    site: 'kwork',
    url: location.href,
    inbox: num('a[href*="/inbox"] .js-unread-count, a[href*="/inbox"] .count, .header-inbox-count'),
    orders: num('a[href*="/manage_orders"] .count, a[href*="/orders"] .count'),
    title: document.title
  };
})()"""

FL_BADGE_JS = r"""(() => {
  const num = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return 0;
    const m = (el.textContent || '').match(/\d+/);
    return m ? parseInt(m[0], 10) : 0;
  };
  return {
    site: 'fl',
    url: location.href,
    messages: num('a[href*="/messages"] .b-bar__counter, a[href*="/messages"] .badge, [data-qa="messages-counter"]'),
    title: document.title
  };
})()"""


def read_cdp_endpoint(port_file: pathlib.Path = DEFAULT_CDP_PORT_FILE) -> Tuple[int, str]:
    if not port_file.exists():
        raise FileNotFoundError(
            f"Chrome DevToolsActivePort not found at {port_file}. "
            "Open Google Chrome and enable remote debugging at chrome://inspect/#remote-debugging."
        )
    lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError(f"Invalid DevToolsActivePort format in {port_file}")
    return int(lines[0]), lines[1]


def read_cdp_port(port_file: pathlib.Path = DEFAULT_CDP_PORT_FILE) -> int:
    port, _ = read_cdp_endpoint(port_file)
    return port


class BrowserCdpClient:
    """Single persistent Browser-level CDP WebSocket client (compatible with Chrome 136+ remote debugging)."""

    def __init__(self, ws_url: str) -> None:
        self.ws = LocalWebSocket(ws_url, timeout=300.0)
        self.ws.sock.settimeout(30.0)
        self._next_id = 1

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, session_id: Optional[str] = None) -> Dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        payload: Dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        self.ws.send_text(json.dumps(payload))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on {method}: {msg['error']}")
                return msg.get("result", {})

    def eval_on_target(self, target_id: str, expression: str) -> Any:
        attached = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        sid = attached["sessionId"]
        try:
            res = self.call(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True},
                session_id=sid,
            )
            return res.get("result", {}).get("value")
        finally:
            try:
                self.call("Target.detachFromTarget", {"sessionId": sid})
            except Exception:
                pass

    def poll_once(self) -> Dict[str, int]:
        targets = self.call("Target.getTargets").get("targetInfos", [])
        snapshot: Dict[str, int] = {}
        for t in targets:
            if t.get("type") != "page":
                continue
            url = str(t.get("url") or "")
            tid = t.get("targetId")
            if not tid:
                continue
            if "kwork.ru" in url and "kwork_inbox" not in snapshot:
                data = self.eval_on_target(tid, KWORK_BADGE_JS) or {}
                snapshot["kwork_inbox"] = int(data.get("inbox", 0))
                snapshot["kwork_orders"] = int(data.get("orders", 0))
            elif "fl.ru" in url and "fl_messages" not in snapshot:
                data = self.eval_on_target(tid, FL_BADGE_JS) or {}
                snapshot["fl_messages"] = int(data.get("messages", 0))
        return snapshot

    def close(self) -> None:
        self.ws.close()


def detect_badge_increase(prev: Dict[str, int], curr: Dict[str, int]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for key, val in curr.items():
        old = prev.get(key, 0)
        if val > old:
            events.append({"metric": key, "previous": old, "current": val})
    return events


def run_cdp_watcher(interval_sec: int, port_file: pathlib.Path, max_polls: int = 0) -> int:
    port, ws_path = read_cdp_endpoint(port_file)
    ws_url = f"ws://127.0.0.1:{port}{ws_path}"
    client = BrowserCdpClient(ws_url)
    try:
        baseline = client.poll_once()
        print(
            json.dumps({"status": "watching_cdp", "port": port, "baseline": baseline}, ensure_ascii=False),
            flush=True,
        )

        polls = 0
        while max_polls == 0 or polls < max_polls:
            time.sleep(interval_sec)
            polls += 1
            current = client.poll_once()
            changes = detect_badge_increase(baseline, current)
            if changes:
                print(
                    json.dumps(
                        {"event": "new_freelance_activity", "mode": "cdp", "changes": changes, "snapshot": current},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return 0
            baseline = current
        return 0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# IMAP email notification mode (Mode 1A — works even with built-in Antigravity browser)
# ---------------------------------------------------------------------------
def decode_mime_header(raw: Optional[str]) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    out: List[str] = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(chunk)
    return "".join(out)


def is_freelance_sender(sender: str) -> bool:
    low = sender.lower()
    return ("kwork.ru" in low) or ("fl.ru" in low)


def check_imap_unseen(host: str, user: str, password: str, folder: str = "INBOX") -> List[Dict[str, str]]:
    matches: List[Dict[str, str]] = []
    with imaplib.IMAP4_SSL(host, 993) as conn:
        conn.login(user, password)
        conn.select(folder, readonly=True)
        status, data = conn.search(None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return matches
        ids = data[0].split()[-20:]  # inspect only newest 20 unseen messages
        for msg_id in ids:
            st, msg_data = conn.fetch(msg_id, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            parsed = email.message_from_bytes(msg_data[0][1])
            sender = decode_mime_header(parsed.get("From"))
            if is_freelance_sender(sender):
                matches.append(
                    {
                        "id": msg_id.decode("ascii", errors="ignore"),
                        "from": sender,
                        "subject": decode_mime_header(parsed.get("Subject")),
                        "date": decode_mime_header(parsed.get("Date")),
                    }
                )
    return matches


def run_imap_watcher(host: str, user: str, password: str, interval_sec: int, max_polls: int = 0) -> int:
    seen_ids = {m["id"] for m in check_imap_unseen(host, user, password)}
    print(json.dumps({"status": "watching_imap", "host": host, "initial_unseen": len(seen_ids)}), flush=True)

    polls = 0
    while max_polls == 0 or polls < max_polls:
        time.sleep(interval_sec)
        polls += 1
        current = check_imap_unseen(host, user, password)
        fresh = [m for m in current if m["id"] not in seen_ids]
        if fresh:
            print(
                json.dumps(
                    {"event": "new_freelance_activity", "mode": "imap", "emails": fresh},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 0
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-token local freelance notification watcher")
    parser.add_argument("--mode", choices=["cdp", "imap"], required=True)
    parser.add_argument("--interval", type=int, default=120, help="Polling interval in seconds (default: 120)")
    parser.add_argument("--port-file", type=pathlib.Path, default=DEFAULT_CDP_PORT_FILE)
    parser.add_argument("--imap-host", default=os.environ.get("WATCHER_IMAP_HOST", ""))
    parser.add_argument("--imap-user", default=os.environ.get("WATCHER_IMAP_USER", ""))
    args = parser.parse_args(argv)

    if args.mode == "cdp":
        return run_cdp_watcher(args.interval, args.port_file)

    imap_pass = os.environ.get("WATCHER_IMAP_PASS", "")
    if not (args.imap_host and args.imap_user and imap_pass):
        print("Error: --imap-host, --imap-user, and env WATCHER_IMAP_PASS are required for imap mode.", file=sys.stderr)
        return 2
    return run_imap_watcher(args.imap_host, args.imap_user, imap_pass, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
