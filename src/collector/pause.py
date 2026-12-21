"""Bounded, job-scoped stop signal. Only the hosted reader polls for it."""

import json
import os
import re
import subprocess
import threading
import time

from .codec import require


class PauseCheck:
    def __init__(self, group):
        require(re.fullmatch(r"[a-f0-9]{32}", group))
        self.name = "hold-" + group
        self.token = os.environ.pop("GH_TOKEN")
        self.due = 0.0
        self.lock = threading.Lock()
        self.reason = None

    def _query(self):
        path = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/artifacts?per_page=1&name="
        raw = subprocess.check_output(
            ["gh", "api", path + self.name],
            timeout=8,
            stderr=subprocess.DEVNULL,
            env={
                "PATH": os.environ["PATH"],
                "HOME": os.environ.get("HOME", "/tmp"),
                "GH_TOKEN": self.token,
                "GH_PROMPT_DISABLED": "1",
            },
        )
        return bool(json.loads(raw)["artifacts"])

    def check(self):
        with self.lock:
            if self.reason or time.monotonic() < self.due:
                return self.reason
            for i in range(3):
                try:
                    if self._query():
                        self.reason = "peer_pause"
                    self.due = time.monotonic() + 10
                    return self.reason
                except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
                    if i < 2:
                        time.sleep(2**i)
            self.reason = "coordination_unavailable"
            return self.reason
