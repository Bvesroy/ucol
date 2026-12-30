"""SmolVM microVM sandbox provider adapter."""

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


class SmolVMProvider(SandboxProviderAdapter):
    """Real smolvm CLI adapter for local microVM sandboxes."""

    provider_name = "smolvm"

    def __init__(
        self,
        binary_path: str | None = None,
        checkpoint_dir: str | Path | None = None,
    ) -> None:
        self._binary_path = binary_path
        self._checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else Path("data/checkpoints/smolvm")

    def _resolve_binary(self) -> str | None:
        if self._binary_path:
            return self._binary_path if Path(self._binary_path).exists() else None
        found = shutil.which("smolvm")
        if found:
            return found
        fallback = Path("/Users/bves/.local/bin/smolvm")
        if fallback.exists():
            return str(fallback)
        return None

    def _run_cli(
        self,
        args: list[str],
        *,
        timeout_sec: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        binary = self._resolve_binary()
        if not binary:
            raise FileNotFoundError("smolvm binary not found")
        return subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )

    def _parse_text_ls(self, stdout: str) -> list[dict[str, Any]]:
        """Fallback parser for tabular `smolvm machine ls` output."""
        resources: list[dict[str, Any]] = []
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        for line in lines:
            if line.startswith("NAME") or set(line) <= {"-"}:
                continue
            parts = line.split()
            if len(parts) < 5:
                continue
            name = parts[0]
            state = parts[1].lower()
            try:
                cpus = int(parts[2])
            except ValueError:
                cpus = 1
            try:
                memory_mib = int(parts[3])
            except ValueError:
                memory_mib = 512
            resources.append(
                {
                    "name": name,
                    "state": state,
                    "cpus": cpus,
                    "memory_mib": memory_mib,
                    "overlay_gb": 20,
                    "storage_gb": None,
                    "network": True,
                    "port_mappings": [],
                }
            )
        return resources

    def list_resources(self) -> list[dict[str, Any]]:
        binary = self._resolve_binary()
        if not binary:
            return []
        try:
            proc = self._run_cli(["machine", "ls", "--json"], timeout_sec=15)
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, list):
                    return parsed
            proc_text = self._run_cli(["machine", "ls"], timeout_sec=15)
            if proc_text.returncode == 0:
                return self._parse_text_ls(proc_text.stdout)
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError, json.JSONDecodeError):
            return []
        return []

    def _probe_subcommand(self, args: list[str], timeout_sec: int = 10) -> CapabilityStatus:
        """Independently probe a smolvm subcommand capability."""
        try:
            proc = self._run_cli(args, timeout_sec=timeout_sec)
            if proc.returncode == 0:
                return CapabilityStatus.VERIFIED
            combined = f"{proc.stdout}\n{proc.stderr}".lower()
            if "unrecognized subcommand" in combined or "unknown command" in combined:
                return CapabilityStatus.UNSUPPORTED
            return CapabilityStatus.TEMPORARILY_UNAVAILABLE
        except subprocess.TimeoutExpired:
            return CapabilityStatus.UNKNOWN
        except FileNotFoundError:
            return CapabilityStatus.TEMPORARILY_UNAVAILABLE
        except OSError:
            return CapabilityStatus.UNKNOWN

    def capabilities(self) -> dict[str, CapabilityStatus]:
        binary = self._resolve_binary()
        if not binary:
            return {
                "provision": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                "exec": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                "snapshot": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                "ssh": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            }
        # Probe machine listing first to verify hypervisor/CLI runtime health.
        ls_status = self._probe_subcommand(["machine", "ls", "--json"], timeout_sec=15)
        if ls_status != CapabilityStatus.VERIFIED:
            ls_status = self._probe_subcommand(["machine", "ls"], timeout_sec=15)

        if ls_status != CapabilityStatus.VERIFIED:
            return {
                "provision": ls_status,
                "exec": ls_status,
                "snapshot": CapabilityStatus.UNKNOWN,
                "ssh": CapabilityStatus.UNKNOWN,
            }

        return {
            "provision": self._probe_subcommand(["machine", "create", "--help"]),
            "exec": self._probe_subcommand(["machine", "exec", "--help"]),
            "snapshot": self._probe_subcommand(["machine", "checkpoint", "--help"]),
            "ssh": self._probe_subcommand(["machine", "ssh-config", "--help"]),
        }

    def health_check(self) -> dict[str, Any]:
        caps = self.capabilities()
        if caps["exec"] == CapabilityStatus.VERIFIED:
            resources = self.list_resources()
            return {
                "status": "healthy",
                "detail": f"smolvm CLI available ({len(resources)} machine(s) discovered)",
                "capabilities": {k: v.value for k, v in caps.items()},
            }
        return {
            "status": "unavailable",
            "detail": "smolvm CLI not available or unresponsive",
            "capabilities": {k: v.value for k, v in caps.items()},
        }

    def discover(self) -> list[SandboxProfile]:
        caps = self.capabilities()
        if caps["exec"] != CapabilityStatus.VERIFIED:
            return []

        arch = _normalize_arch()
        profiles: list[SandboxProfile] = []
        for item in self.list_resources():
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            cpus = int(item.get("cpus") or 1)
            ram_mb = int(item.get("memory_mib") or 512)
            disk_gb = item.get("storage_gb") or item.get("overlay_gb") or 20
            disk_mb = int(disk_gb) * 1024
            network_enabled = bool(item.get("network", True))
            port_mappings = item.get("port_mappings") or []
            has_ssh = any(
                isinstance(pm, dict) and pm.get("guest") == 22
                for pm in port_mappings
            )
            state = str(item.get("state") or "unknown").lower()
            availability = "available" if state in {"running", "stopped", "paused"} else "unavailable"

            profiles.append(
                SandboxProfile(
                    schema_version="2.0",
                    profile_id=f"smolvm:{name.lower()}",
                    provider=self.provider_name,
                    resource_id=name,
                    os="linux",
                    arch=arch,
                    cpu_cores=cpus,
                    ram_mb=ram_mb,
                    disk_mb=disk_mb,
                    network_policy="nat" if network_enabled else "none",
                    isolation_level="microvm",
                    capabilities={
                        "provision": caps["provision"],
                        "exec": caps["exec"],
                        "snapshot": caps["snapshot"],
                        "ssh": CapabilityStatus.VERIFIED if has_ssh else CapabilityStatus.UNSUPPORTED,
                    },
                    health_status="healthy",
                    availability=availability,
                    cost_hint="local_free",
                )
            )
        return profiles

    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        name = spec.name or f"ucol-{uuid.uuid4().hex[:8]}"
        image = spec.image or "ubuntu:24.04"
        args = [
            "machine",
            "create",
            "--name",
            name,
            "--image",
            image,
            "--cpus",
            str(max(1, spec.cpu_cores)),
            "--memory",
            str(max(256, spec.ram_mb)),
        ]
        if spec.checkpoint_id:
            args.extend(["--from", spec.checkpoint_id])

        proc = self._run_cli(args, timeout_sec=120)
        if proc.returncode != 0:
            raise RuntimeError(f"smolvm provision failed: {proc.stderr.strip() or proc.stdout.strip()}")

        for profile in self.discover():
            if profile.resource_id == name:
                return profile

        return SandboxProfile(
            schema_version="2.0",
            profile_id=f"smolvm:{name.lower()}",
            provider=self.provider_name,
            resource_id=name,
            os=spec.os,
            arch=spec.arch or _normalize_arch(),
            cpu_cores=spec.cpu_cores,
            ram_mb=spec.ram_mb,
            disk_mb=spec.disk_mb,
            network_policy=spec.network_policy,
            isolation_level="microvm",
            capabilities=self.capabilities(),
            health_status="healthy",
            availability="available",
            cost_hint="local_free",
        )

    def allocate(self, resource_id: str, session_id: str) -> dict[str, Any]:
        resources = {r.get("name"): r for r in self.list_resources()}
        info = resources.get(resource_id)
        if info is None:
            raise ValueError(f"smolvm machine not found: {resource_id}")

        state = str(info.get("state") or "").lower()
        if state == "paused":
            proc = self._run_cli(["machine", "resume", "--name", resource_id], timeout_sec=60)
            if proc.returncode != 0:
                raise RuntimeError(f"smolvm resume failed: {proc.stderr.strip()}")
        elif state != "running":
            proc = self._run_cli(["machine", "start", "--name", resource_id], timeout_sec=60)
            if proc.returncode != 0:
                raise RuntimeError(f"smolvm start failed: {proc.stderr.strip()}")

        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "session_id": session_id,
            "state": "running",
        }

    def connect(self, resource_id: str) -> dict[str, Any]:
        proc = self._run_cli(["machine", "status", "--name", resource_id], timeout_sec=15)
        if proc.returncode != 0:
            raise RuntimeError(f"smolvm connect/status failed: {proc.stderr.strip()}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "transport": "smolvm_exec",
            "status_output": proc.stdout.strip(),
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
        args = ["machine", "exec", "--name", resource_id]
        if working_dir:
            args.extend(["-w", working_dir])
        if env:
            for key, value in env.items():
                args.extend(["-e", f"{key}={value}"])
        args.extend(["--timeout", f"{max(1, timeout_sec)}s", "--", "/bin/sh", "-lc", cmd_str])

        start = time.monotonic()
        try:
            proc = self._run_cli(args, timeout_sec=timeout_sec + 10)
            duration = round(time.monotonic() - start, 3)
            return ExecutionOutput(
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_sec=duration,
                timed_out=False,
                command=cmd_str,
            )
        except subprocess.TimeoutExpired as exc:
            duration = round(time.monotonic() - start, 3)
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecutionOutput(
                exit_code=124,
                stdout=stdout,
                stderr=stderr or f"Command timed out after {timeout_sec}s",
                duration_sec=duration,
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
                timeout_sec=30,
            )
            if probe.exit_code != 0:
                return []
            target_paths = [line.strip() for line in probe.stdout.splitlines() if line.strip()]

        artifacts: list[CollectedArtifact] = []
        with tempfile.TemporaryDirectory(prefix="smolvm-art-") as tmpdir:
            for remote_path in target_paths:
                clean_rel = remote_path
                if remote_path.startswith(working_dir.rstrip("/") + "/"):
                    clean_rel = remote_path[len(working_dir.rstrip("/")) + 1 :]
                local_target = Path(tmpdir) / os.path.basename(remote_path)
                try:
                    proc = self._run_cli(
                        ["machine", "cp", f"{resource_id}:{remote_path}", str(local_target)],
                        timeout_sec=30,
                    )
                    if proc.returncode == 0 and local_target.exists() and local_target.is_file():
                        artifacts.append(CollectedArtifact.from_bytes(clean_rel, local_target.read_bytes()))
                except (subprocess.TimeoutExpired, OSError):
                    continue
        return artifacts

    def checkpoint(self, resource_id: str, label: str | None = None) -> dict[str, Any]:
        self._checkpoint_dir.mkdir(parents=True, exist_ok=True)
        tag = label or uuid.uuid4().hex[:10]
        output_path = self._checkpoint_dir / f"{resource_id}-{tag}.checkpoint"
        proc = self._run_cli(
            ["machine", "checkpoint", "--name", resource_id, "--output", str(output_path)],
            timeout_sec=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"smolvm checkpoint failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return {
            "checkpoint_id": str(output_path),
            "provider": self.provider_name,
            "resource_id": resource_id,
        }

    def terminate(self, resource_id: str) -> bool:
        try:
            proc = self._run_cli(["machine", "stop", "--name", resource_id], timeout_sec=30)
            return proc.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False
