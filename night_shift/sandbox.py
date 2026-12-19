"""A thin wrapper around the Daytona Python SDK.

The current SDK (`pip install "daytona[v0-sdk]"`, 2.x) has two namespaces:
`Daytona().v2` (current API) and `Daytona().v0` (the older API that most examples
show: `create()`, `sandbox.process.exec()`, `sandbox.fs.upload_file()`).
DAYTONA_API=auto tries v2 first and falls back to v0, so the demo works with either.
"""

from __future__ import annotations

import re
import shlex
import threading
from dataclasses import dataclass
from typing import Dict, Optional

from . import config


@dataclass
class ExecResult:
    exit_code: int
    output: str


class SandboxError(Exception):
    pass


_root_client = None
_root_lock = threading.Lock()


def _root():
    """One Daytona client for the whole process (the SDK recommends this)."""
    global _root_client
    with _root_lock:
        if _root_client is None:
            if not config.daytona_configured():
                raise SandboxError("DAYTONA_API_KEY is not set in .env")
            from daytona import Daytona, DaytonaConfig
            _root_client = Daytona(DaytonaConfig(api_key=config.DAYTONA_API_KEY))
        return _root_client


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "code", "") or "")


class DaytonaSandbox:
    """create() -> run()/write()/clone() -> delete()."""

    def __init__(self) -> None:
        self.api = ""
        self.id = ""
        self.home = "/home/daytona"
        self.python = "python3"
        self._sb = None

    # ---- lifecycle -----------------------------------------------------------
    def create(self) -> "DaytonaSandbox":
        errors = []
        order = {"v2": ["v2"], "v0": ["v0"]}.get(config.DAYTONA_API, ["v2", "v0"])
        for api in order:
            try:
                self._sb = self._create_v2() if api == "v2" else self._create_v0()
                self.api = api
                break
            except Exception as exc:
                errors.append(f"{api}: {exc}")
        if self._sb is None:
            raise SandboxError("Could not create a Daytona sandbox. " + " | ".join(errors))
        self.id = str(getattr(self._sb, "id", "") or "")
        home = self.run("pwd", timeout=30).output.strip().splitlines()
        if home and home[-1].startswith("/"):
            self.home = home[-1]
        probe = self.run("command -v python3 || command -v python", timeout=30).output.strip().splitlines()
        if probe and probe[-1].startswith("/"):
            self.python = probe[-1]
        return self

    def _create_v2(self):
        d = _root().v2
        labels = {"app": "night-shift"}
        try:
            sandbox = d.create(config.DAYTONA_IMAGE or None, labels=labels, wait_seconds=120)
        except Exception as exc:
            if _error_code(exc) != "DEFAULT_IMAGE_NOT_CONFIGURED" and "DEFAULT_IMAGE" not in str(exc):
                raise
            # No platform default image: register a public Python image once, then boot it.
            name = "night-shift-" + re.sub(r"[^a-z0-9]+", "-", config.DAYTONA_FALLBACK_IMAGE.lower()).strip("-")
            d.images.pull(config.DAYTONA_FALLBACK_IMAGE, name=name, timeout=600)
            sandbox = d.create(name, labels=labels, wait_seconds=120)
        if getattr(sandbox, "state", "started") != "started":
            sandbox.wait(timeout=120)
        return sandbox

    def _create_v0(self):
        return _root().v0.create()

    def delete(self) -> None:
        if self._sb is None:
            return
        sandbox, self._sb = self._sb, None
        if self.api == "v2":
            _root().v2.delete(sandbox)
        else:
            _root().v0.delete(sandbox)

    # ---- operations ----------------------------------------------------------
    def path(self, *parts: str) -> str:
        return "/".join([self.home.rstrip("/")] + [p.strip("/") for p in parts if p])

    def run(self, command: str, cwd: Optional[str] = None, timeout: int = 300) -> ExecResult:
        """Run a shell command; stdout and stderr come back together."""
        command = f"{command} 2>&1"
        if self.api == "v2":
            result = self._sb.exec(command, cwd=cwd, timeout=timeout, execution_timeout=timeout)
            code = result.exit_code if result.exit_code is not None else -1
            return ExecResult(code, result.output or "")
        wrapped = f"sh -c {shlex.quote(command)}"
        response = self._sb.process.exec(wrapped, cwd=cwd, timeout=timeout)
        code = response.exit_code if response.exit_code is not None else -1
        return ExecResult(code, response.result or "")

    def write(self, remote_path: str, content: bytes) -> None:
        if self.api == "v2":
            parent = remote_path.rsplit("/", 1)[0]
            self.run(f"mkdir -p {shlex.quote(parent)}", timeout=30)
            self._sb.fs.write_bytes(remote_path, content)
        else:
            parent = remote_path.rsplit("/", 1)[0]
            self.run(f"mkdir -p {shlex.quote(parent)}", timeout=30)
            self._sb.fs.upload_file(content, remote_path)

    def write_files(self, files: Dict[str, bytes]) -> None:
        """Write many files (absolute sandbox paths) with as few round trips as possible."""
        if not files:
            return
        parents = sorted({path.rsplit("/", 1)[0] for path in files})
        self.run("mkdir -p " + " ".join(shlex.quote(p) for p in parents), timeout=60)
        if self.api == "v2":
            result = self._sb.fs.write_many(dict(files))
            errors = getattr(result, "errors", None)
            if errors:
                raise SandboxError(f"Could not write files in the sandbox: {errors}")
        else:
            for path, content in files.items():
                self._sb.fs.upload_file(content, path)

    def remove(self, remote_path: str) -> None:
        self.run(f"rm -f {shlex.quote(remote_path)}", timeout=30)

    def clone(self, url: str, dest: str) -> ExecResult:
        """Clone with git in the sandbox, falling back to the SDK's git API."""
        result = self.run(f"git clone --depth 1 {shlex.quote(url)} {shlex.quote(dest)}", timeout=180)
        if result.exit_code == 0:
            return result
        try:
            self.run(f"rm -rf {shlex.quote(dest)}", timeout=60)
            if self.api == "v2":
                self._sb.git.clone(url, dest, depth=1, timeout=180)
            else:
                self._sb.git.clone(url, dest)
            return ExecResult(0, f"cloned {url} with the Daytona git API")
        except Exception as exc:
            return ExecResult(1, f"{result.output}\nDaytona git API: {exc}")
