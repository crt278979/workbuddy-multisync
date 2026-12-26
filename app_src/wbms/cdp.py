"""Minimal Chrome DevTools Protocol client (stdlib only) for local WorkBuddy windows.

Used for:
- '刷新运行中的分身窗口' after a live sync so sidebar picks up newly synced sessions
  (Page.reload only reloads renderer UI; agent daemon/background tasks keep running).
- End-to-end verification (evaluate document title/text).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.parse
import urllib.request
from typing import Any, Optional


def _http_json(url: str, timeout: float = 3.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def list_targets(port: int, timeout: float = 3.0) -> list[dict]:
    try:
        data = _http_json(f"http://127.0.0.1:{port}/json/list", timeout=timeout)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def pick_main_page(targets: list[dict]) -> Optional[dict]:
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        return None
    for t in pages:
        u = (t.get("url") or "").lower()
        if "devtools" in u:
            continue
        if "workbuddy" in u or "index.html" in u or u.startswith("file://") or u.startswith("app://") or u.startswith("http://localhost") or u.startswith("http://127.0.0.1"):
            return t
    return pages[0]


class MiniWS:
    """Tiny RFC6455 WebSocket client sufficient for CDP text frames."""

    def __init__(self, ws_url: str, timeout: float = 8.0):
        u = urllib.parse.urlparse(ws_url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.path = u.path + (("?" + u.query) if u.query else "")
        self.timeout = timeout
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WebSocket handshake failed: {head[:120]!r}")
        self._buf = rest

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        header = bytearray([0x81])  # FIN + text
        mask = os.urandom(4)
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", ln)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", ln)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else None
            data = self._recv_exact(ln)
            if mask_key:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # close
                raise ConnectionError("WebSocket closed by server")
            if opcode == 0x9:  # ping -> pong
                self._send_control(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                return data.decode("utf-8", errors="replace")
            # continuation frames (unlikely for CDP JSON) -> return decoded

    def _send_control(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytes([0x80 | opcode, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + masked)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def cdp_call(ws_url: str, method: str, params: Optional[dict] = None, timeout: float = 8.0) -> dict:
    ws = MiniWS(ws_url, timeout=timeout)
    try:
        ws.send_text(json.dumps({"id": 1, "method": method, "params": params or {}}))
        for _ in range(30):
            msg = json.loads(ws.recv_text())
            if msg.get("id") == 1:
                return msg
        return {"error": {"message": "no response for id"}}
    finally:
        ws.close()


def reload_profile_window(port: int) -> tuple[bool, str]:
    targets = list_targets(port)
    page = pick_main_page(targets)
    if not page:
        return False, f"未在端口 {port} 找到可刷新的分身窗口（分身可能未运行或未开启调试端口）"
    resp = cdp_call(page["webSocketDebuggerUrl"], "Page.reload", {"ignoreCache": False})
    if "error" in resp:
        return False, f"刷新失败: {resp['error']}"
    return True, "已刷新分身窗口界面（后台任务未中断）"


def evaluate_in_page(port: int, expression: str, timeout: float = 8.0) -> tuple[bool, Any]:
    targets = list_targets(port)
    page = pick_main_page(targets)
    if not page:
        return False, f"未找到端口 {port} 的页面"
    resp = cdp_call(
        page["webSocketDebuggerUrl"],
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": False},
        timeout=timeout,
    )
    if "error" in resp:
        return False, resp["error"]
    return True, (resp.get("result") or {}).get("result", {}).get("value")
