from __future__ import annotations

import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any


class RunnerError(Exception):
    pass


@dataclass
class RunResult:
    rc: int
    stdout: str
    stderr: str
    duration_ms: int


class BaseRunner:
    name = "base"
    bind_address: str | None = None

    def describe(self) -> str:
        return self.name

    def run(self, program: str, args: list[str], *, timeout: float,
            stdin_data: bytes | None = None, cwd: str | None = None) -> RunResult:
        raise NotImplementedError

    @staticmethod
    def _finish(proc: subprocess.CompletedProcess[bytes], started: float) -> RunResult:
        return RunResult(
            rc=int(proc.returncode),
            stdout=(proc.stdout or b"").decode("utf-8", "replace"),
            stderr=(proc.stderr or b"").decode("utf-8", "replace"),
            duration_ms=int((time.monotonic() - started) * 1000),
        )


class LocalRunner(BaseRunner):
    name = "local"

    def run(self, program: str, args: list[str], *, timeout: float,
            stdin_data: bytes | None = None, cwd: str | None = None) -> RunResult:
        exe = shutil.which(program)
        if not exe:
            raise RunnerError(f"program not available on runner: {program}")
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [exe, *args],
                input=stdin_data,
                capture_output=True,
                timeout=timeout,
                cwd=cwd,
            )
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(f"command exceeded {timeout:.0f}s timeout") from exc
        except OSError as exc:
            raise RunnerError(f"could not execute {program}: {exc}") from exc
        return self._finish(proc, started)


class SSHRunner(BaseRunner):
    name = "ssh"

    def __init__(self, host: str, user: str, port: int = 22,
                 identity: str | None = None, options: list[str] | None = None):
        self.host = host
        self.user = user
        self.port = int(port)
        self.identity = identity
        self.options = options or []

    def describe(self) -> str:
        return f"ssh://{self.user}@{self.host}:{self.port}"

    def run(self, program: str, args: list[str], *, timeout: float,
            stdin_data: bytes | None = None, cwd: str | None = None) -> RunResult:
        remote = shlex.join([program, *args])
        cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={max(5, min(15, int(timeout)))}",
        ]
        if self.identity:
            cmd += ["-i", self.identity]
        if self.bind_address:
            cmd += ["-b", self.bind_address]
        for opt in self.options:
            cmd += ["-o", opt]
        cmd += ["-p", str(self.port), f"{self.user}@{self.host}", "--", remote]
        started = time.monotonic()
        try:
            proc = subprocess.run(cmd, input=stdin_data, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(f"ssh command exceeded {timeout:.0f}s timeout") from exc
        except OSError as exc:
            raise RunnerError(f"ssh failed: {exc}") from exc
        if proc.returncode == 255:
            err = (proc.stderr or b"").decode("utf-8", "replace")
            raise RunnerError(f"ssh transport error: {err.strip()[:300]}")
        return self._finish(proc, started)


class DockerRunner(BaseRunner):
    name = "docker"

    def __init__(self, container: str):
        self.container = container

    def describe(self) -> str:
        return f"docker://{self.container}"

    def run(self, program: str, args: list[str], *, timeout: float,
            stdin_data: bytes | None = None, cwd: str | None = None) -> RunResult:
        cmd = ["docker", "exec", "-i", self.container, program, *args]
        started = time.monotonic()
        try:
            proc = subprocess.run(cmd, input=stdin_data, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(f"docker exec exceeded {timeout:.0f}s timeout") from exc
        except OSError as exc:
            raise RunnerError(f"docker failed: {exc}") from exc
        return self._finish(proc, started)


def build_runner(config: dict[str, Any]) -> BaseRunner:
    kind = config.get("type", "local")
    if kind == "local":
        return LocalRunner()
    if kind == "ssh":
        return SSHRunner(
            host=str(config["host"]),
            user=str(config["user"]),
            port=int(config.get("port", 22)),
            identity=config.get("identity"),
            options=[str(o) for o in config.get("options", [])],
        )
    if kind == "docker":
        container = str(config.get("container") or "").strip()
        if not container:
            raise RunnerError("docker runner needs a 'container'")
        return DockerRunner(container)
    raise RunnerError(f"unknown runner type: {kind}")
