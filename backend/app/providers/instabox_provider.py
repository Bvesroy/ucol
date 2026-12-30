"""Instabox cloud sandbox provider adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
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


class InstaboxProvider(SandboxProviderAdapter):
    """Real instabox CLI + ~/.config/instabox/profiles/ inventory adapter."""

    provider_name = "instabox"

    def __init__(
        self,
        binary_path: str | None = None,
        profiles_dir: str | Path | None = None,
        profile_id: str | None = None,
    ) -> None:
        self._binary_path = binary_path
        self._profiles_dir = (
            Path(profiles_dir)
            if profiles_dir
            else Path.home() / ".config" / "instabox" / "profiles"
        )
        self._profile_id = profile_id or os.environ.get("INSTABOX_PROFILE")

    def _resolve_binary(self) -> str | None:
        if self._binary_path:
            return self._binary_path if Path(self._binary_path).exists() else None
        found = shutil.which("instabox")
        if found:
            return found
        fallback = Path("/Users/bves/.local/bin/instabox")
        if fallback.exists():
            return str(fallback)
        return None

    def _resolve_profile_key_env(self, profile_id: str | None = None) -> dict[str, str] | None:
        """Return a subprocess env with INSTABOX_API_KEY for an explicitly selected profile_id."""
        if os.environ.get("INSTABOX_API_KEY"):
            return None
        target_profile = (profile_id or self._profile_id or "").strip()
        if not target_profile:
            return None
        # Reject path traversal or invalid characters in profile_id
        if "/" in target_profile or "\\" in target_profile or ".." in target_profile:
            return None
        if not self._profiles_dir.exists() or not self._profiles_dir.is_dir():
            return None
        key_file = (self._profiles_dir / f"{target_profile}.key").resolve()
        if key_file.parent != self._profiles_dir.resolve() or not key_file.is_file():
            return None
        try:
            key_val = key_file.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not key_val:
            return None
        env = os.environ.copy()
        env["INSTABOX_API_KEY"] = key_val
        return env

    def _run_cli(
        self,
        args: list[str],
        *,
        timeout_sec: int = 20,
    ) -> subprocess.CompletedProcess[str]:
        binary = self._resolve_binary()
        if not binary:
            raise FileNotFoundError("instabox binary not found")
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        if proc.returncode != 0 and ("session expired" in combined or "unauthenticated" in combined):
            key_env = self._resolve_profile_key_env()
            if key_env is not None:
                return subprocess.run(
                    [binary, *args],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    env=key_env,
                    check=False,
                )
        return proc

    def _discover_local_profile_ids(self) -> list[str]:
        """List profile IDs from ~/.config/instabox/profiles/ without reading secret files."""
        if not self._profiles_dir.exists() or not self._profiles_dir.is_dir():
            return []
        stems: set[str] = set()
        for entry in self._profiles_dir.iterdir():
            if entry.is_file() and entry.suffix in {".json", ".key"}:
                stems.add(entry.stem)
        return sorted(stems)

    def _auth_status(self) -> tuple[bool, str]:
        binary = self._resolve_binary()
        if not binary:
            return False, "instabox CLI not installed"
        try:
            proc = self._run_cli(["whoami", "--json"], timeout_sec=15)
            combined = f"{proc.stdout}\n{proc.stderr}".strip()
            lowered = combined.lower()
            if proc.returncode == 0 and "session expired" not in lowered and "unauthenticated" not in lowered:
                return True, "authenticated"
            if "session expired" in lowered or "unauthenticated" in lowered or "login" in lowered:
                return False, "session expired (unauthenticated)"
            return False, combined or f"whoami exited with code {proc.returncode}"
        except subprocess.TimeoutExpired:
            return False, "instabox whoami timed out"
        except OSError as exc:
            return False, f"instabox CLI error: {type(exc).__name__}"

    def capabilities(self) -> dict[str, CapabilityStatus]:
        authed, _ = self._auth_status()
        state = CapabilityStatus.VERIFIED if authed else CapabilityStatus.TEMPORARILY_UNAVAILABLE
        return {
            "provision": state,
            "exec": state,
            "snapshot": state,
            "ssh": state,
        }

    def health_check(self) -> dict[str, Any]:
        authed, reason = self._auth_status()
        caps = {
            k: (CapabilityStatus.VERIFIED if authed else CapabilityStatus.TEMPORARILY_UNAVAILABLE).value
            for k in ("provision", "exec", "snapshot", "ssh")
        }
        profile_ids = self._discover_local_profile_ids()
        if authed:
            return {
                "status": "healthy",
                "detail": f"instabox authenticated ({len(profile_ids)} local profile(s))",
                "capabilities": caps,
            }
        return {
            "status": "degraded",
            "detail": f"instabox unavailable: {reason} ({len(profile_ids)} local profile(s) found)",
            "capabilities": caps,
        }

    def list_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        authed, _ = self._auth_status()
        if authed:
            try:
                proc = self._run_cli(["ls", "--json"], timeout_sec=15)
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    items = parsed if isinstance(parsed, list) else parsed.get("boxes", [])
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        rid = str(item.get("name") or item.get("id") or "").strip()
                        if rid:
                            seen_ids.add(rid)
                            resources.append({
                                "id": rid,
                                "kind": "sandbox",
                                "state": item.get("state", "unknown"),
                                "vcpus": item.get("vcpus", 4),
                                "mem_mib": item.get("mem_mib", 8192),
                            })
            except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
                pass

        for profile_id in self._discover_local_profile_ids():
            if profile_id not in seen_ids:
                resources.append({
                    "id": profile_id,
                    "kind": "profile",
                    "state": "configured" if authed else "session_expired",
                    "vcpus": 4,
                    "mem_mib": 8192,
                })
        return resources

    def discover(self) -> list[SandboxProfile]:
        authed, _ = self._auth_status()
        cap_state = CapabilityStatus.VERIFIED if authed else CapabilityStatus.TEMPORARILY_UNAVAILABLE
        health = "healthy" if authed else "degraded"
        availability = "available" if authed else "unavailable"

        profiles: list[SandboxProfile] = []
        for res in self.list_resources():
            rid = str(res["id"])
            profiles.append(
                SandboxProfile(
                    schema_version="2.0",
                    profile_id=f"instabox:{rid}",
                    provider=self.provider_name,
                    resource_id=rid,
                    os="linux",
                    arch="amd64",
                    cpu_cores=int(res.get("vcpus") or 4),
                    ram_mb=int(res.get("mem_mib") or 8192),
                    disk_mb=20480,
                    network_policy="internet",
                    isolation_level="cloud_vm",
                    capabilities={
                        "provision": cap_state,
                        "exec": cap_state,
                        "snapshot": cap_state,
                        "ssh": cap_state,
                    },
                    health_status=health,
                    availability=availability,
                    cost_hint="cloud_paid",
                )
            )
        return profiles

    def provision(self, spec: ProvisionSpec) -> SandboxProfile:
        name = spec.name or f"ucol-{uuid.uuid4().hex[:8]}"
        args = [
            "create",
            "--name",
            name,
            "--vcpus",
            str(max(1, spec.cpu_cores)),
            "--mem-mib",
            str(max(512, spec.ram_mb)),
        ]
        if spec.checkpoint_id:
            args.extend(["--snapshot", spec.checkpoint_id])
        proc = self._run_cli(args, timeout_sec=120)
        if proc.returncode != 0:
            raise RuntimeError(f"instabox provision failed: {proc.stderr.strip() or proc.stdout.strip()}")

        return SandboxProfile(
            schema_version="2.0",
            profile_id=f"instabox:{name}",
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
        authed, reason = self._auth_status()
        if not authed:
            raise RuntimeError(f"instabox unavailable: {reason}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "session_id": session_id,
            "state": "allocated",
        }

    def connect(self, resource_id: str) -> dict[str, Any]:
        authed, reason = self._auth_status()
        if not authed:
            raise RuntimeError(f"instabox unavailable: {reason}")
        return {
            "provider": self.provider_name,
            "resource_id": resource_id,
            "transport": "instabox_ssh",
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
            proc = self._run_cli(["exec", resource_id, "--", "/bin/sh", "-lc", wrapped], timeout_sec=timeout_sec + 10)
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
                stderr=f"instabox exec timed out after {timeout_sec}s",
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
        authed, _ = self._auth_status()
        if not authed or not paths:
            return []
        artifacts: list[CollectedArtifact] = []
        for path in paths:
            out = self.execute(resource_id, f"cat {shlex.quote(path)}", working_dir=working_dir, timeout_sec=20)
            if out.exit_code == 0:
                artifacts.append(CollectedArtifact.from_bytes(path, out.stdout.encode("utf-8", errors="replace")))
        return artifacts

    def checkpoint(self, resource_id: str, label: str | None = None) -> dict[str, Any]:
        snap_name = label or f"ucol-{uuid.uuid4().hex[:8]}"
        proc = self._run_cli(["snapshot", "save", resource_id, "--name", snap_name], timeout_sec=60)
        if proc.returncode != 0:
            raise RuntimeError(f"instabox checkpoint failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return {
            "checkpoint_id": snap_name,
            "provider": self.provider_name,
            "resource_id": resource_id,
        }

    def terminate(self, resource_id: str) -> bool:
        try:
            proc = self._run_cli(["rm", resource_id], timeout_sec=30)
            return proc.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False
