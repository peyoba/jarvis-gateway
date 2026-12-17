"""Bounded, zero-tool Hermes AIAgent in a disposable, non-gateway subprocess."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from jarvis_gateway.services.bean_digest import DigestError
from jarvis_gateway.services.record_providers import SAFETY_PROMPT

MAX_OUTPUT = 4 * 1024 * 1024


def hermes_runtime():
    source = Path.home() / ".hermes/hermes-agent"
    python = source / "venv/bin/python"
    if python.is_file() and (source / "agent/safe_worker_policy.py").is_file() and (source / "run_agent.py").is_file():
        return python, source
    return None


class HermesMinutes:
    def __init__(self, config, *, stop_event=None):
        self.config = dict(config)
        self.stop = stop_event or threading.Event()

    def _execute(self, messages, *, max_tokens=700, probe=False):
        runtime = hermes_runtime()
        if runtime is None:
            raise DigestError("hermes_unavailable")
        python, source = runtime
        timeout = self.config["timeout"]
        payload = {"model": self.config["model"], "timeout": timeout, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": SAFETY_PROMPT}] + messages, "probe": probe}
        runner = Path(__file__).with_name("hermes_minutes_runner.py")
        with tempfile.TemporaryDirectory(prefix="jarvis-hermes-") as temporary:
            work = Path(temporary)
            with tempfile.TemporaryFile() as incoming, tempfile.TemporaryFile() as outgoing:
                incoming.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                incoming.seek(0)
                env = os.environ.copy()
                env["PYTHONIOENCODING"] = "utf-8"
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                proc = subprocess.Popen([str(python), "-I", str(runner), str(source), str(work)],
                                        stdin=incoming, stdout=outgoing, stderr=subprocess.DEVNULL,
                                        cwd=work, env=env, start_new_session=True)
                deadline = time.monotonic() + timeout
                try:
                    while proc.poll() is None:
                        if self.stop.is_set() or time.monotonic() >= deadline:
                            raise DigestError("hermes_timeout_or_cancelled")
                        if os.fstat(outgoing.fileno()).st_size > MAX_OUTPUT:
                            raise DigestError("hermes_output_too_large")
                        self.stop.wait(0.05)
                    outgoing.seek(0)
                    raw = outgoing.read(MAX_OUTPUT + 1)
                    if proc.returncode or len(raw) > MAX_OUTPUT:
                        raise DigestError("hermes_summary_failed")
                    try:
                        result = json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise DigestError("hermes_invalid_response") from None
                    if not isinstance(result, dict) or result.get("ok") is not True:
                        raise DigestError("hermes_summary_failed")
                    if not probe and (not isinstance(result.get("text"), str) or not result["text"].strip()):
                        raise DigestError("hermes_invalid_response")
                    return result
                finally:
                    # No detached shared owner is involved; this process group is ours alone.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)

    def __call__(self, messages, **kwargs):
        return self._execute(messages, max_tokens=kwargs.get("max_tokens", 700))["text"]

    def probe(self):
        """No inference: construct agent and confirm safety policy + empty tools."""
        return self._execute([], probe=True)
