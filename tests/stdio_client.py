"""Runs the real server as a client would: a child process, one JSON message per line."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "scripts", "server.py")
MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


class Client:
    def __init__(self, env, server=SERVER, program=sys.executable):
        base = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
        for name in list(base):
            if name.startswith(("OPENGATEWAY_", "PLUGIN_")):
                del base[name]
        self.process = subprocess.Popen(
            [program, server],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(base, **env),
        )
        self.messages, self.stderr = [], []
        self._new = threading.Condition()
        self._ids = itertools.count(1)
        self._readers = [threading.Thread(target=t, daemon=True) for t in (self._read, self._log)]
        for reader in self._readers:
            reader.start()

    def _read(self):
        for line in self.process.stdout:
            with self._new:
                self.messages.append(json.loads(line.decode("utf-8")))
                self._new.notify_all()

    def _log(self):
        for line in self.process.stderr:
            self.stderr.append(line.decode("utf-8", "replace"))

    def write(self, message):
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def begin(self, method, params=None):
        number = next(self._ids)
        message = {"jsonrpc": "2.0", "id": number, "method": method}
        if params is not None:
            message["params"] = params
        self.write(message)
        return number

    def notify(self, method, params):
        self.write({"jsonrpc": "2.0", "method": method, "params": params})

    def find(self, wanted, timeout=20.0):
        deadline = time.monotonic() + timeout
        with self._new:
            while True:
                for message in self.messages:
                    if wanted(message):
                        return message
                left = deadline - time.monotonic()
                if left <= 0 or not self._new.wait(left):
                    raise AssertionError(f"No answer. stderr: {''.join(self.stderr)}")

    def wait(self, number, timeout=20.0):
        return self.find(lambda m: isinstance(m, dict) and m.get("id") == number, timeout)

    def request(self, method, params=None, timeout=20.0):
        return self.wait(self.begin(method, params), timeout)

    def call(self, name, arguments=None, timeout=20.0):
        params = {"name": name, "arguments": arguments or {}}
        return self.request("tools/call", params, timeout)["result"]

    def said(self, name, arguments=None, timeout=20.0):
        """The parsed text of a call that must succeed."""
        result = self.call(name, arguments, timeout)
        assert not result["isError"], result
        return json.loads(result["content"][-1]["text"])

    def refused(self, name, arguments=None, timeout=20.0):
        result = self.call(name, arguments, timeout)
        assert result["isError"], result
        return result["content"][0]["text"]

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                raise
            for reader in self._readers:
                reader.join(5)
            self.process.stdout.close()
            self.process.stderr.close()
        return self.process.returncode
