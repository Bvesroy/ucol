"""Docker container sandbox provider adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any
import uuid

from app.providers.base import (
    CollectedArtifact,
    ExecutionOutput,
    ProvisionSpec,
    SandboxProviderAdapter,
)
from app.schemas.execution import CapabilityStatus, SandboxProfile


def _normalize_arch() -> str:
    raw = platform.machine().lower()
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    if raw in {"x86_64", "amd64"}:
        return "amd64"
    return raw or "unknown"


class DockerProvider(SandboxProviderAdapter):
    """Real Docker CLI adapter checking daemon availability."""

    provider_name = "docker"

    def __init__(self, binary_path: str | None = None, default_image: str = "python:3.12-slim") -> None:
        self._binary_path = binary_path
        self._default_image = default_image

    def _resolve_binary(self) -> str | None:
        if self._binary_path:
            return self._binary_path if Path(self._binary_path).exists() else None
        return shutil.which("docker")

    def _run_cli(
        self,
        args: list[str],
        *,
        timeout_sec: int = 20,
    ) -> subprocess.CompletedProcess[str]:
        binary = self._resolve_binary()
        if not binary:
            raise FileNotFoundError("docker binary not found")
        return subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )

    def _daemon_status(self) -> tuple[bool, str]:
        if not self._resolve_binary():
            return False, "docker CLI not installed"
        try:
            proc = self._run_cli(["info", "--format", "{{.ServerVersion}}"], timeout_sec=10)
            if proc.returncode == 0 and proc.stdout.strip():
                return True, f"docker daemon {proc.stdout.strip()}"
            err = proc.stderr.strip() or proc.stdout.strip() or "docker daemon unreachable"
            return False, err
        except subprocess.TimeoutExpired:
            return False, "docker info timed out"
        except OSError as exc:
            return False, f"docker CLI error: {type(exc).__name__}"

    def capabilities(self) -> dict[str, CapabilityStatus]:
        running, _ = self._daemon_status()
        if running:
            return {
                "provision": CapabilityStatus.VERIFIED,
                "exec": CapabilityStatus.VERIFIED,
                "snapshot": CapabilityStatus.VERIFIED,
                "ssh": CapabilityStatus.UNSUPPORTED,
            }
        return {
            "provision": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            "exec": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            "snapshot": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            "ssh": CapabilityStatus.UNSUPPORTED,
        }

    def health_check(self) -> dict[str, Any]:
        running, detail = self._daemon_status()
        caps = self.capabilities()
        return {
            "status": "healthy" if running else "unavailable",
            "detail": detail,
            "capabilities": {k: v.value for k, v in caps.items()},
        }

    def list_resources(self) -> list[dict[str, Any]]:
        running, _ = self._daemon_status()
        if not running:
            return []
        resources: list[dict[str, Any]] = []
        try:
            proc = self._run_cli(["ps", "-a", "--format", "{{json .}}"], timeout_sec=15)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    name = str(item.get("Names") or item.get("ID") or "").strip()
                    if name:
                        resources.append(
                            {
                                "id": name,
                                "image": item.get("Image", self._default_image),
                                "state": str(item.get("State", "unknown")).lower(),
                            }
                        )
        except (subprocess.TimeoutExpired, OSError):
            pass
        return resources

    def discover(self) -> list[SandboxProfile]:
        running, _ = self._daemon_status()
        if not running:
            return []

        caps = self.capabilities()
        arch = _normalize_arch()
        profiles = [
            SandboxProfile(
                schema_version="2.0",
                profile_id="docker:local",
                provider=self.provider_name,
                resource_id="local",
                os="linux",
                arch=arch,
                cpu_cores=2,
                ram_mb=2048,
                disk_mb=10240,
                network_policy="restricted",
                isolation_level="container",
                capabilities=caps,
                health_status="healthy",
                availability="available",
                cost_hint="local_free",
            )
        ]

        for res in self.list_resources():
            rid = str(res["id"])
            state = str(res.get("state") or "unknown")
            profiles.append(
                SandboxProfile(
                    schema_version="2.0",
                    profile_id=f"docker:{rid}",
                    provider=self.provider_name,
                    resource_id=rid,
                    os="linux",
                    arch=arch,
                    cpu_cores=2,
                    ram_mb=2048,
                    disk_mb=10240,
                    network_policy="restricted",
                    isolation_level="container",
                    capabilities=caps,
                    health_status="healthy",
                    availability="available" if state in {"running", "exited", "created"} else "unavailable",
                    cost_hint="local_free",
                )
            )
        return profiles

    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        name = spec.name or f"ucol-{uuid.uuid4().hex[:8]}"
        image = spec.image or spec.checkpoint_id or self._default_image
        args = [
            "run",
            "-d",
            "--name",
            name,
            "--cpus",
            str(max(1, spec.cpu_cores)),
            "--memory",
            f"{max(128, spec.ram_mb)}m",
            "-w",
            spec.working_dir,
        ]
        if spec.network_policy == "none":
            args.extend(["--network", "none"])
        for k, v in spec.env.items():
            args.extend(["-e", f"{k}={v}"])
        args.extend([image, "sleep", "infinity"])

        proc = self._run_cli(args, timeout_sec=120)
        if proc.returncode != 0:
            raise RuntimeError(f"docker provision failed: {proc.stderr.strip() or proc.stdout.strip()}")

        return SandboxProfile(
            schema_version="2.0",
            profile_id=f"docker:{name}",
            provider=self.provider_name,
            resource_id=name,
            os="linux",
            arch=spec.arch or _normalize_arch(),
            cpu_cores=spec.cpu_cores,
            ram_mb=spec.ram_mb,
            disk_mb=spec.disk_mb,
            network_policy=spec.network_policy,
            isolation_level="container",
            capabilities=self.capabilities(),
            health_status="healthy",
            availability="available",
            cost_hint="local_free",
        )

    def allocate(self, resource_id: str, session_id: str) -> dict[str, Any]:
        running, detail = self._daemon_status()
        if not running:
            raise RuntimeError(f"docker unavailable: {detail}")
        if resource_id == "local":
            spec = ProvisionSpec(name=f"ucol-{session_id[:8]}")
            profile = self.provision(spec)
            resource_id = profile.resource_id
        else:
            self._run_cli(["start", resource_id], timeout_sec=30)
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "session_id": session_id,
            "state": "running",
        }

    def connect(self, resource_id: str) -> dict[str, Any]:
        proc = self._run_cli(["inspect", "--format", "{{.State.Status}}", resource_id], timeout_sec=10)
        if proc.returncode != 0:
            raise RuntimeError(f"docker inspect failed: {proc.stderr.strip()}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "transport": "docker_exec",
            "state": proc.stdout.strip(),
        }

    def execute(
        self,
        resource_id: str,
        command: str | list[str],
        *,
        working_dir: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int = 300,
    ) -> ExecutionOutput:
        cmd_str = command if isinstance(command, str) else shlex.join(command)
        args = ["exec"]
        if working_dir:
            args.extend(["-w", working_dir])
        if env:
            for k, v in env.items():
                args.extend(["-e", f"{k}={v}"])
        args.extend([resource_id, "/bin/sh", "-lc", cmd_str])

        start = time.monotonic()
        try:
            proc = self._run_cli(args, timeout_sec=timeout_sec)
            return ExecutionOutput(
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_sec=round(time.monotonic() - start, 3),
                timed_out=False,
                command=cmd_str,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecutionOutput(
                exit_code=124,
                stdout=exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr=f"docker exec timed out after {timeout_sec}s",
                duration_sec=round(time.monotonic() - start, 3),
                timed_out=True,
                command=cmd_str,
            )

    def collect_artifacts(
        self,
        resource_id: str,
        paths: list[str] | None = None,
        *,
        working_dir: str = "/workspace",
    ) -> list[CollectedArtifact]:
        target_paths = paths
        if not target_paths:
            probe = self.execute(
                resource_id,
                f"find {shlex.quote(working_dir)} -maxdepth 3 -type f 2>/dev/null | head -n 50",
                timeout_sec=20,
            )
            if probe.exit_code != 0:
                return []
            target_paths = [line.strip() for line in probe.stdout.splitlines() if line.strip()]

        artifacts: list[CollectedArtifact] = []
        with tempfile.TemporaryDirectory(prefix="docker-art-") as tmpdir:
            for remote_path in target_paths:
                clean_rel = remote_path
                if remote_path.startswith(working_dir.rstrip("/") + "/"):
                    clean_rel = remote_path[len(working_dir.rstrip("/")) + 1 :]
                local_target = Path(tmpdir) / os.path.basename(remote_path)
                try:
                    proc = self._run_cli(["cp", f"{resource_id}:{remote_path}", str(local_target)], timeout_sec=30)
                    if proc.returncode == 0 and local_target.exists() and local_target.is_file():
                        artifacts.append(CollectedArtifact.from_bytes(clean_rel, local_target.read_bytes()))
                except (subprocess.TimeoutExpired, OSError):
                    continue
        return artifacts

    def checkpoint(self, resource_id: str, label: str | None = None) -> dict[str, Any]:
        tag = label or f"ucol-ckpt-{uuid.uuid4().hex[:8]}"
        image_ref = f"ucol/{resource_id}:{tag}".lower()
        proc = self._run_cli(["commit", resource_id, image_ref], timeout_sec=60)
        if proc.returncode != 0:
            raise RuntimeError(f"docker commit failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return {
            "checkpoint_id": image_ref,
            "provider": self.provider_name,
            "resource_id": resource_id,
        }

    def terminate(self, resource_id: str) -> bool:
        try:
            proc = self._run_cli(["rm", "-f", resource_id], timeout_sec=30)
            return proc.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False
