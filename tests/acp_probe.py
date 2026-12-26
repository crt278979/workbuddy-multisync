"""Real ACP stdio client to test WorkBuddy's own session/load context restoration.

Only calls initialize + session/load or session/resume (local history replay).
NEVER calls session/prompt -> zero LLM inference, zero credits consumed.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from typing import Any, Optional


class AcpClient:
    def __init__(self, cmd: list[str], env: dict, cwd: str, timeout: float = 90.0):
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.timeout = timeout
        self.q: queue.Queue = queue.Queue()
        self.stderr_lines: list[str] = []
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        self._t_out = threading.Thread(target=self._read_stdout, daemon=True)
        self._t_err = threading.Thread(target=self._read_stderr, daemon=True)
        self._t_out.start()
        self._t_err.start()
        self._next_id = 1

    def _read_stdout(self):
        buf = b""
        fd = self.proc.stdout.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    s = line.decode("utf-8", errors="replace").strip()
                    if s.startswith("{"):
                        try:
                            self.q.put(json.loads(s))
                        except Exception:
                            pass
        except Exception as e:
            self.q.put({"_eof": str(e)})

    def _read_stderr(self):
        try:
            for ln in iter(self.proc.stderr.readline, b""):
                s = ln.decode("utf-8", errors="replace").rstrip()
                self.stderr_lines.append(s)
                if len(self.stderr_lines) > 300:
                    self.stderr_lines.pop(0)
        except Exception:
            pass

    def request(self, method: str, params: dict, timeout: Optional[float] = None) -> tuple[Any, list[dict]]:
        rid = self._next_id
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        notifications = []
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            try:
                item = self.q.get(timeout=max(0.1, min(1.0, deadline - time.time())))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"ACP 进程退出 (code={self.proc.returncode}): {'\n'.join(self.stderr_lines[-20:])}")
                continue
            if "_eof" in item:
                raise RuntimeError("ACP stdout 提前结束")
            if item.get("id") == rid and ("result" in item or "error" in item):
                return item, notifications
            # Server-to-client request (e.g. permission or fs read/write): auto-deny / minimal response so worker doesn't hang
            if "id" in item and "method" in item and item.get("method") != "session/update":
                self._auto_reply(item)
                continue
            notifications.append(item)
        raise TimeoutError(f"ACP 请求超时: {method}，stderr 尾部: {' | '.join(self.stderr_lines[-10:])}")

    def _auto_reply(self, item: dict):
        method = item.get("method", "")
        rid = item["id"]
        result = None
        if method == "session/request_permission":
            result = {"outcome": {"outcome": "cancelled"}}
        else:
            result = None
        try:
            self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except Exception:
            pass

    def initialize(self) -> dict:
        resp, _ = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "codebuddy-web-ui", "version": "1.0.0"},
            },
        )
        if "error" in resp:
            raise RuntimeError(f"initialize 失败: {resp['error']}")
        return resp.get("result") or {}

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=0x08000000,
                    timeout=10,
                )
            except Exception:
                pass


def summarize_replay(notifications: list[dict]) -> dict:
    counts = {}
    user_texts = []
    assistant_texts = []
    tool_calls = []
    history_meta = []
    for n in notifications:
        params = n.get("params") or {}
        upd = params.get("update") or {}
        kind = upd.get("sessionUpdate")
        if kind:
            counts[kind] = counts.get(kind, 0) + 1
        if kind == "user_message_chunk":
            content = upd.get("content") or {}
            txt = content.get("text") if isinstance(content, dict) else str(content)
            if txt:
                if user_texts and user_texts[-1].get("_open"):
                    user_texts[-1]["text"] += txt
                else:
                    user_texts.append({"text": txt, "_open": True})
            # mark open false when non-chunk event? Simpler: collect chunks per messageId
        elif kind == "agent_message_chunk":
            content = upd.get("content") or {}
            txt = content.get("text") if isinstance(content, dict) else str(content)
            if txt:
                assistant_texts.append(txt)
        elif kind == "tool_call":
            tool_calls.append(upd.get("title") or upd.get("toolCallId") or "")
        meta = upd.get("_meta") or params.get("_meta") or {}
        if isinstance(meta, dict) and "historyReplay" in str(meta):
            history_meta.append(str(meta)[:120])
    return {
        "counts": counts,
        "user_chunk_texts": [u["text"] for u in user_texts],
        "assistant_text_total_len": sum(len(x) for x in assistant_texts),
        "tool_call_count": len(tool_calls),
        "history_meta_count": len(history_meta),
    }
