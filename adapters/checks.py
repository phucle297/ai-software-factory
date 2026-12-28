"""A local MCP server that lets a native agent run its task's own gates by name.

The CLI starts check_relay.py, which only copies bytes between its standard streams and a private
socket. The harness answers here, so the agent never sees gate commands or their environment.
Supports MCP clients with the initialize handshake (up to 2025-11-25) and stateless ones (2026-07-28).
"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading

HANDSHAKE = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
STATELESS = "2026-07-28"
MESSAGE_LIMIT = 1 << 20
_VERSION = "io.modelcontextprotocol/protocolVersion"
_INFO = {"name": "checks", "version": "1"}
_CACHE = {"ttlMs": 0, "cacheScope": "private"}


class CheckServer:
    def __init__(self, names, run):
        """run(name, cancel) returns a JSON object or raises ValueError with text for the agent."""
        self.names, self.run = list(names), run
        self.stop, self.busy = threading.Event(), threading.Lock()
        self.connections, self.threads = set(), []

    def __enter__(self):
        self.folder = tempfile.mkdtemp(prefix="aisf-")  # Private to this user. Short enough for a socket path.
        self.path = path = os.path.join(self.folder, "s")
        try:
            self.listener = socket.socket(socket.AF_UNIX)
            self.listener.bind(path)
            self.listener.listen()
        except OSError as error:
            self.listener.close()
            shutil.rmtree(self.folder)
            raise ValueError(f"cannot offer checks to the agent: {error}") from None
        relay = Path(__file__).with_name("check_relay.py")
        self.command = [sys.executable, "-I", str(relay), path]
        self._start(self._accept)
        return self

    def _start(self, target, *args):
        thread = threading.Thread(target=target, args=args, name="check-server", daemon=True)
        self.threads.append(thread)
        thread.start()

    def __exit__(self, *_):
        """Return only when no gate is running, so the caller can inspect the worktree."""
        self.stop.set()
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as wake:
            wake.settimeout(1)
            wake.connect(self.path)  # Closing a listener does not end a blocked accept on every system.
        self.threads[0].join(2)
        self.listener.close()
        for connection in list(self.connections):
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        with self.busy:
            shutil.rmtree(self.folder, ignore_errors=True)
        for thread in self.threads:
            thread.join(2)

    def _accept(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            if self.stop.is_set():
                connection.close()
                return
            self.connections.add(connection)
            self._start(self._serve, connection)

    def _serve(self, connection):
        try:
            with connection, connection.makefile("rb") as lines:
                while line := lines.readline(MESSAGE_LIMIT):
                    reply = self._answer(line)
                    if reply:
                        connection.sendall(json.dumps({"jsonrpc": "2.0", **reply}).encode() + b"\n")
        except (OSError, ValueError):
            pass  # The client or this server closed the connection.
        finally:
            self.connections.discard(connection)

    def _answer(self, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return {"id": None, "error": {"code": -32700, "message": "Parse error"}}
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return {"id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if "id" not in message:
            return None  # A notification.
        reply = {"id": message["id"]}
        params = message.get("params", {})
        meta = params.get("_meta") if isinstance(params, dict) else None
        version = meta.get(_VERSION) if isinstance(meta, dict) else None
        if not isinstance(params, dict):
            error = {"code": -32602, "message": "Invalid params"}
        elif version not in (None, STATELESS, *HANDSHAKE):
            error = {"code": -32022, "message": "Unsupported protocol version",
                     "data": {"supported": [STATELESS, *HANDSHAKE], "requested": version}}
        else:
            result, error = self._result(message["method"], params)
            if error is None:
                return dict(reply, result={"resultType": "complete", **result} if version == STATELESS else result)
        return dict(reply, error=error)

    def _result(self, method, params):
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {"protocolVersion": asked if asked in HANDSHAKE else HANDSHAKE[0],
                    "capabilities": {"tools": {}}, "serverInfo": _INFO}, None
        if method == "server/discover":
            return {"supportedVersions": [STATELESS, *HANDSHAKE], "capabilities": {"tools": {}},
                    "_meta": {"io.modelcontextprotocol/serverInfo": _INFO}, **_CACHE}, None
        if method == "ping":
            return {}, None
        if method == "tools/list":
            return {"tools": [{
                "name": "check",
                "description": "Run one of the operator's checks on a copy of your current files. "
                               "Returns its exit code and the end of its output. This is feedback only.",
                "inputSchema": {"type": "object", "required": ["name"], "additionalProperties": False,
                                "properties": {"name": {"type": "string", "enum": self.names}}}}], **_CACHE}, None
        if method == "tools/call" and params.get("name") == "check":
            failed, text = self._check(params.get("arguments"))
            return {"content": [{"type": "text", "text": text}], "isError": failed}, None
        return None, ({"code": -32602, "message": "Unknown tool"} if method == "tools/call"
                      else {"code": -32601, "message": "Method not found"})

    def _check(self, arguments):
        """Return (failed, text). A gate that ran is a result, whether or not it passed."""
        if (not isinstance(arguments, dict) or arguments.keys() != {"name"}
                or not isinstance(arguments["name"], str) or arguments["name"] not in self.names):
            return True, f"Pass only a name from {json.dumps(self.names)}"
        with self.busy:
            if self.stop.is_set():
                return True, "The invocation has ended"
            try:
                return False, json.dumps(self.run(arguments["name"], self.stop), ensure_ascii=False)
            except (ValueError, OSError) as error:
                return True, str(error)
