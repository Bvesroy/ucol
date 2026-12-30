"""Altare Go cloud sandbox provider adapter."""

from __future__ import annotations

from pathlib import Path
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


class AltareProvider(SandboxProviderAdapter):
    """Real altr CLI + ~/.config/altare/accounts/ inventory adapter."""

    provider_name = "altare"

    def __init__(
        self,
        binary_path: str | None = None,
        accounts_dir: str | Path | None = None,
    ) -> None:
        self._binary_path = binary_path
        self._accounts_dir = (
            Path(accounts_dir)
            if accounts_dir
            else Path.home() / ".config" / "altare" / "accounts"
        )

    def _resolve_binary(self) -> str | None:
        if self._binary_path:
            return self._binary_path if Path(self._binary_path).exists() else None
        found = shutil.which("altr")
        if found:
            return found
        fallback = Path("/Users/bves/.local/bin/altr")
        if fallback.exists():
            return str(fallback)
        return None

    def _run_cli(
        self,
        args: list[str],
        *,
        timeout_sec: int = 20,
    ) -> subprocess.CompletedProcess[str]:
        binary = self._resolve_binary()
        if not binary:
            raise FileNotFoundError("altr binary not found")
        return subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )

    def _discover_account_names(self) -> list[str]:
        """List account directory names under ~/.config/altare/accounts/ without reading tokens."""
        if not self._accounts_dir.exists() or not self._accounts_dir.is_dir():
            return []
        return sorted(entry.name for entry in self._accounts_dir.iterdir() if entry.is_dir())

    def _auth_and_go_status(self) -> tuple[bool, bool, str]:
        binary = self._resolve_binary()
        if not binary:
            return False, False, "altr CLI not installed"
        try:
            whoami = self._run_cli(["whoami"], timeout_sec=15)
            if whoami.returncode != 0:
                msg = whoami.stderr.strip() or whoami.stdout.strip() or "not authenticated"
                return False, False, msg
            go_help = self._run_cli(["go", "--help"], timeout_sec=10)
            go_ok = go_help.returncode == 0
            first_line = next((line.strip() for line in whoami.stdout.splitlines() if line.strip()), "authenticated")
            return True, go_ok, first_line
        except subprocess.TimeoutExpired:
            return False, False, "altr whoami timed out"
        except OSError as exc:
            return False, False, f"altr CLI error: {type(exc).__name__}"

    def capabilities(self, _status: tuple[bool, bool, str] | None = None) -> dict[str, CapabilityStatus]:
        authed, go_ok, _ = _status if _status is not None else self._auth_and_go_status()
        if not authed:
            return {
                "provision": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                "exec": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
                "snapshot": CapabilityStatus.UNSUPPORTED,
                "ssh": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            }
        go_state = CapabilityStatus.VERIFIED if go_ok else CapabilityStatus.TEMPORARILY_UNAVAILABLE
        return {
            "provision": go_state,
            "exec": go_state,
            "snapshot": CapabilityStatus.UNSUPPORTED,
            "ssh": go_state,
        }

    def health_check(self) -> dict[str, Any]:
        status_tuple = self._auth_and_go_status()
        authed, go_ok, detail = status_tuple
        caps = self.capabilities(_status=status_tuple)
        accounts = self._discover_account_names()
        status = "healthy" if (authed and go_ok) else "unavailable"
        return {
            "status": status,
            "detail": f"altare: {detail} ({len(accounts)} account(s) in inventory)",
            "capabilities": {k: v.value for k, v in caps.items()},
        }

    def list_resources(self, _status: tuple[bool, bool, str] | None = None) -> list[dict[str, Any]]:
        authed, go_ok, _ = _status if _status is not None else self._auth_and_go_status()
        accounts = self._discover_account_names()
        resources: list[dict[str, Any]] = []

        if authed and go_ok:
            resources.append(
                {
                    "id": "default",
                    "kind": "account",
                    "state": "available",
                    "cpu_cores": 4,
                    "ram_mb": 8192,
                    "disk_mb": 40960,
                }
            )
            try:
                ls_proc = self._run_cli(["go", "ls"], timeout_sec=15)
                if ls_proc.returncode == 0:
                    for line in ls_proc.stdout.splitlines():
                        stripped = line.strip()
                        if not stripped or stripped.startswith(("0 of", "No machines", "NAME")):
                            continue
                        machine_id = stripped.split()[0]
                        if machine_id and machine_id != "default":
                            resources.append(
                                {
                                    "id": machine_id,
                                    "kind": "go_machine",
                                    "state": "running",
                                    "cpu_cores": 4,
                                    "ram_mb": 8192,
                                    "disk_mb": 40960,
                                }
                            )
            except (subprocess.TimeoutExpired, OSError):
                pass

        for acct in accounts:
            resources.append(
                {
                    "id": acct,
                    "kind": "account",
                    "state": "available" if (authed and go_ok) else "unavailable",
                    "cpu_cores": 4,
                    "ram_mb": 8192,
                    "disk_mb": 40960,
                }
            )
        return resources

    def discover(self) -> list[SandboxProfile]:
        status_tuple = self._auth_and_go_status()
        caps = self.capabilities(_status=status_tuple)
        authed, go_ok, _ = status_tuple
        health = "healthy" if (authed and go_ok) else "unavailable"
        availability = "available" if (authed and go_ok) else "unavailable"

        profiles: list[SandboxProfile] = []
        for res in self.list_resources(_status=status_tuple):
            rid = str(res["id"])
            profiles.append(
                SandboxProfile(
                    schema_version="2.0",
                    profile_id=f"altare:{rid}",
                    provider=self.provider_name,
                    resource_id=rid,
                    os="linux",
                    arch="amd64",
                    cpu_cores=int(res.get("cpu_cores") or 4),
                    ram_mb=int(res.get("ram_mb") or 8192),
                    disk_mb=int(res.get("disk_mb") or 40960),
                    network_policy="internet",
                    isolation_level="cloud_vm",
                    capabilities=caps,
                    health_status=health,
                    availability=availability,
                    cost_hint="cloud_paid",
                )
            )
        return profiles

    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        name = spec.name or f"ucol-{uuid.uuid4().hex[:8]}"
        args = ["go", "-d", "--idle", "30m"]
        if spec.image:
            args.extend(["--image", spec.image])
        proc = self._run_cli(args, timeout_sec=120)
        if proc.returncode != 0:
            raise RuntimeError(f"altr go provision failed: {proc.stderr.strip() or proc.stdout.strip()}")

        return SandboxProfile(
            schema_version="2.0",
            profile_id=f"altare:{name}",
            provider=self.provider_name,
            resource_id=name,
            os="linux",
            arch="amd64",
            cpu_cores=spec.cpu_cores,
            ram_mb=spec.ram_mb,
            disk_mb=spec.disk_mb,
            network_policy=spec.network_policy,
            isolation_level="cloud_vm",
            capabilities=self.capabilities(),
            health_status="healthy",
            availability="available",
            cost_hint="cloud_paid",
        )

    def allocate(self, resource_id: str, session_id: str) -> dict[str, Any]:
        authed, go_ok, detail = self._auth_and_go_status()
        if not (authed and go_ok):
            raise RuntimeError(f"altare unavailable: {detail}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "session_id": session_id,
            "state": "allocated",
        }

    def connect(self, resource_id: str) -> dict[str, Any]:
        authed, go_ok, detail = self._auth_and_go_status()
        if not (authed and go_ok):
            raise RuntimeError(f"altare unavailable: {detail}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "transport": "altr_go_exec",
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
        wrapped = f"cd {shlex.quote(working_dir)} && {cmd_str}" if working_dir else cmd_str
        start = time.monotonic()
        try:
            proc = self._run_cli(
                ["go", "exec", resource_id, "--", "/bin/sh", "-lc", wrapped],
                timeout_sec=timeout_sec + 10,
            )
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
                stderr=f"altr go exec timed out after {timeout_sec}s",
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
        if not paths:
            return []
        artifacts: list[CollectedArtifact] = []
        with tempfile.TemporaryDirectory(prefix="altr-art-") as tmpdir:
            for remote_path in paths:
                local_path = Path(tmpdir) / Path(remote_path).name
                try:
                    proc = self._run_cli(["go", "cp", f"{resource_id}:{remote_path}", str(local_path)], timeout_sec=30)
                    if proc.returncode == 0 and local_path.exists() and local_path.is_file():
                        artifacts.append(CollectedArtifact.from_bytes(remote_path, local_path.read_bytes()))
                except (subprocess.TimeoutExpired, OSError):
                    continue
        return artifacts

    def checkpoint(self, resource_id: str, label: str | None = None) -> dict[str, Any]:
        raise NotImplementedError("Altare Go does not support portable checkpoints")

    def terminate(self, resource_id: str) -> bool:
        try:
            proc = self._run_cli(["go", "pause", resource_id], timeout_sec=30)
            return proc.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False
