"""Phase 2 tests for sandbox provider adapters, capability discovery, and live SmolVM discovery."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from app.providers.altare_provider import AltareProvider
from app.providers.base import ExecutionOutput, ProvisionSpec, SandboxProviderAdapter
from app.providers.docker_provider import DockerProvider
from app.providers.instabox_provider import InstaboxProvider
from app.providers.smolvm_provider import SmolVMProvider
from app.schemas.execution import CapabilityStatus, SandboxProfile
from app.services.sandbox_manager import SandboxManager


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cli"], returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# SmolVMProvider (mocked)
# ---------------------------------------------------------------------------


def test_smolvm_provider_discover_json_and_capabilities(tmp_path: Path) -> None:
    fake_bin = tmp_path / "smolvm"
    fake_bin.write_text("#!/bin/sh\n")
    provider = SmolVMProvider(binary_path=str(fake_bin), checkpoint_dir=tmp_path / "ckpts")

    machines = [
        {
            "name": "Bves",
            "state": "stopped",
            "cpus": 2,
            "memory_mib": 4096,
            "overlay_gb": 20,
            "network": True,
            "port_mappings": [{"guest": 22, "host": 2223, "protocol": "tcp"}],
        },
        {
            "name": "no-ssh-vm",
            "state": "running",
            "cpus": 1,
            "memory_mib": 1024,
            "overlay_gb": 10,
            "network": False,
            "port_mappings": [],
        },
    ]

    def fake_run(args: list[str], *, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
        if args == ["--version"]:
            return _completed(0, "smolvm 0.5.0\n")
        if args == ["machine", "ls", "--json"]:
            return _completed(0, json.dumps(machines))
        if args in (
            ["machine", "create", "--help"],
            ["machine", "exec", "--help"],
            ["machine", "checkpoint", "--help"],
            ["machine", "ssh-config", "--help"],
        ):
            return _completed(0, "usage: smolvm\n")
        raise AssertionError(f"Unexpected args: {args}")

    with patch.object(provider, "_run_cli", side_effect=fake_run):
        caps = provider.capabilities()
        assert caps == {
            "provision": CapabilityStatus.VERIFIED,
            "exec": CapabilityStatus.VERIFIED,
            "snapshot": CapabilityStatus.VERIFIED,
            "ssh": CapabilityStatus.VERIFIED,
        }
        health = provider.health_check()
        assert health["status"] == "healthy"

        profiles = provider.discover()
        assert len(profiles) == 2

        bves = profiles[0]
        assert bves.profile_id == "smolvm:bves"
        assert bves.provider == "smolvm"
        assert bves.resource_id == "Bves"
        assert bves.cpu_cores == 2
        assert bves.ram_mb == 4096
        assert bves.disk_mb == 20 * 1024
        assert bves.network_policy == "nat"
        assert bves.isolation_level == "microvm"
        assert bves.cost_hint == "local_free"
        assert bves.capabilities["ssh"] == CapabilityStatus.VERIFIED

        no_ssh = profiles[1]
        assert no_ssh.network_policy == "none"
        assert no_ssh.capabilities["ssh"] == CapabilityStatus.UNSUPPORTED


def test_smolvm_provider_text_fallback_and_unavailable() -> None:
    provider = SmolVMProvider(binary_path="/nonexistent/smolvm")
    caps = provider.capabilities()
    assert all(v == CapabilityStatus.TEMPORARILY_UNAVAILABLE for v in caps.values())
    assert provider.health_check()["status"] == "unavailable"
    assert provider.discover() == []

    parsed = provider._parse_text_ls(
        "NAME              STATE     CPUS  MEMORY  DISK\n"
        "----------------------------------------------\n"
        "Bves              stopped   2     4096    20GB\n"
    )
    assert len(parsed) == 1
    assert parsed[0]["name"] == "Bves"
    assert parsed[0]["cpus"] == 2
    assert parsed[0]["memory_mib"] == 4096


def test_smolvm_provider_allocate_execute_timeout_and_terminate(tmp_path: Path) -> None:
    fake_bin = tmp_path / "smolvm"
    fake_bin.write_text("#!/bin/sh\n")
    provider = SmolVMProvider(binary_path=str(fake_bin), checkpoint_dir=tmp_path / "ckpts")

    calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args == ["machine", "ls", "--json"]:
            return _completed(0, json.dumps([{"name": "Bves", "state": "stopped"}]))
        if args == ["machine", "start", "--name", "Bves"]:
            return _completed(0, "started")
        if args[:4] == ["machine", "exec", "--name", "Bves"]:
            if "sleep 5" in args[-1]:
                raise subprocess.TimeoutExpired(cmd=args, timeout=timeout_sec, output="partial", stderr="timed out")
            return _completed(0, "ok\n", "")
        if args == ["machine", "stop", "--name", "Bves"]:
            return _completed(0, "stopped")
        return _completed(1, "", "unexpected")

    with patch.object(provider, "_run_cli", side_effect=fake_run):
        alloc = provider.allocate("Bves", "sess-1")
        assert alloc["state"] == "running"

        out = provider.execute("Bves", "echo ok", working_dir="/workspace", env={"FOO": "bar"}, timeout_sec=10)
        assert out.exit_code == 0
        assert out.stdout == "ok\n"
        assert out.timed_out is False

        timed_out = provider.execute("Bves", "sleep 5", timeout_sec=1)
        assert timed_out.timed_out is True
        assert timed_out.exit_code == 124

        assert provider.terminate("Bves") is True


# ---------------------------------------------------------------------------
# InstaboxProvider (mocked)
# ---------------------------------------------------------------------------


def test_instabox_provider_session_expired_and_local_inventory(tmp_path: Path) -> None:
    fake_bin = tmp_path / "instabox"
    fake_bin.write_text("#!/bin/sh\n")
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    # Create dummy profile files; provider must only read stems, never secret contents
    (profiles_dir / "101424.json").write_text('{"secret":"do-not-read"}')
    (profiles_dir / "3240.key").write_text("SECRET_KEY_MATERIAL")

    provider = InstaboxProvider(binary_path=str(fake_bin), profiles_dir=profiles_dir)

    with patch.object(
        provider,
        "_run_cli",
        return_value=_completed(1, "", "Error: session expired, please run instabox login"),
    ):
        caps = provider.capabilities()
        assert all(v == CapabilityStatus.TEMPORARILY_UNAVAILABLE for v in caps.values())
        health = provider.health_check()
        assert health["status"] == "degraded"
        assert "session expired" in health["detail"].lower()

        profiles = provider.discover()
        assert [p.resource_id for p in profiles] == ["101424", "3240"]
        assert all(p.availability == "unavailable" for p in profiles)
        assert all(p.cost_hint == "cloud_paid" for p in profiles)


def test_instabox_provider_authenticated(tmp_path: Path) -> None:
    fake_bin = tmp_path / "instabox"
    fake_bin.write_text("#!/bin/sh\n")
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    provider = InstaboxProvider(binary_path=str(fake_bin), profiles_dir=profiles_dir)

    def fake_run(args: list[str], *, timeout_sec: int = 20) -> subprocess.CompletedProcess[str]:
        if args == ["whoami", "--json"]:
            return _completed(0, '{"email":"user@example.com"}')
        if args == ["ls", "--json"]:
            return _completed(0, json.dumps([{"name": "box-1", "state": "running", "vcpus": 4, "mem_mib": 8192}]))
        return _completed(0, "")

    with patch.object(provider, "_run_cli", side_effect=fake_run):
        caps = provider.capabilities()
        assert all(v == CapabilityStatus.VERIFIED for v in caps.values())
        profiles = provider.discover()
        assert len(profiles) == 1
        assert profiles[0].profile_id == "instabox:box-1"
        assert profiles[0].availability == "available"


# ---------------------------------------------------------------------------
# AltareProvider (mocked)
# ---------------------------------------------------------------------------


def test_altare_provider_authenticated_and_snapshot_unsupported(tmp_path: Path) -> None:
    fake_bin = tmp_path / "altr"
    fake_bin.write_text("#!/bin/sh\n")
    accounts_dir = tmp_path / "accounts"
    (accounts_dir / "bves").mkdir(parents=True)
    (accounts_dir / "bvesroy").mkdir(parents=True)

    provider = AltareProvider(binary_path=str(fake_bin), accounts_dir=accounts_dir)

    def fake_run(args: list[str], *, timeout_sec: int = 20) -> subprocess.CompletedProcess[str]:
        if args == ["whoami"]:
            return _completed(0, "Logged in as bves\n")
        if args == ["go", "--help"]:
            return _completed(0, "Usage: altr go\n")
        if args == ["go", "ls"]:
            return _completed(0, "NAME STATE\ngo-worker-1 running\n")
        return _completed(0, "")

    with patch.object(provider, "_run_cli", side_effect=fake_run):
        caps = provider.capabilities()
        assert caps["provision"] == CapabilityStatus.VERIFIED
        assert caps["exec"] == CapabilityStatus.VERIFIED
        assert caps["ssh"] == CapabilityStatus.VERIFIED
        assert caps["snapshot"] == CapabilityStatus.UNSUPPORTED

        health = provider.health_check()
        assert health["status"] == "healthy"
        profiles = provider.discover()
        resource_ids = [p.resource_id for p in profiles]
        assert "default" in resource_ids
        assert "go-worker-1" in resource_ids
        assert "bves" in resource_ids
        assert "bvesroy" in resource_ids


def test_altare_provider_unauthenticated(tmp_path: Path) -> None:
    fake_bin = tmp_path / "altr"
    fake_bin.write_text("#!/bin/sh\n")
    provider = AltareProvider(binary_path=str(fake_bin), accounts_dir=tmp_path / "missing")

    with patch.object(provider, "_run_cli", return_value=_completed(1, "", "not authenticated")):
        caps = provider.capabilities()
        assert caps["provision"] == CapabilityStatus.TEMPORARILY_UNAVAILABLE
        assert caps["exec"] == CapabilityStatus.TEMPORARILY_UNAVAILABLE
        assert caps["snapshot"] == CapabilityStatus.UNSUPPORTED
        assert provider.health_check()["status"] == "unavailable"


# ---------------------------------------------------------------------------
# DockerProvider (mocked)
# ---------------------------------------------------------------------------


def test_docker_provider_running_and_stopped(tmp_path: Path) -> None:
    fake_bin = tmp_path / "docker"
    fake_bin.write_text("#!/bin/sh\n")
    provider = DockerProvider(binary_path=str(fake_bin))

    def fake_run_ok(args: list[str], *, timeout_sec: int = 20) -> subprocess.CompletedProcess[str]:
        if args == ["info", "--format", "{{.ServerVersion}}"]:
            return _completed(0, "27.1.1\n")
        if args == ["ps", "-a", "--format", "{{json .}}"]:
            return _completed(0, '{"Names":"dev-box","Image":"python:3.12-slim","State":"running"}\n')
        return _completed(0, "")

    with patch.object(provider, "_run_cli", side_effect=fake_run_ok):
        caps = provider.capabilities()
        assert caps == {
            "provision": CapabilityStatus.VERIFIED,
            "exec": CapabilityStatus.VERIFIED,
            "snapshot": CapabilityStatus.VERIFIED,
            "ssh": CapabilityStatus.UNSUPPORTED,
        }
        profiles = provider.discover()
        assert any(p.profile_id == "docker:local" for p in profiles)
        assert any(p.profile_id == "docker:dev-box" for p in profiles)

    with patch.object(
        provider,
        "_run_cli",
        return_value=_completed(1, "", "Cannot connect to the Docker daemon"),
    ):
        caps_down = provider.capabilities()
        assert caps_down["exec"] == CapabilityStatus.TEMPORARILY_UNAVAILABLE
        assert caps_down["ssh"] == CapabilityStatus.UNSUPPORTED
        assert provider.health_check()["status"] == "unavailable"
        assert provider.discover() == []


# ---------------------------------------------------------------------------
# Capability discovery matrix across all CapabilityStatus values
# ---------------------------------------------------------------------------


def test_capability_discovery_covers_all_statuses() -> None:
    mock_unknown_provider = MagicMock(spec=SandboxProviderAdapter)
    mock_unknown_provider.discover.return_value = [
        SandboxProfile(
            profile_id="custom:p1",
            provider="custom",
            resource_id="p1",
            os="linux",
            arch="amd64",
            cpu_cores=1,
            ram_mb=512,
            disk_mb=1024,
            network_policy="none",
            isolation_level="container",
            capabilities={
                "provision": CapabilityStatus.VERIFIED,
                "exec": CapabilityStatus.UNKNOWN,
                "snapshot": CapabilityStatus.UNSUPPORTED,
                "ssh": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
            },
            health_status="healthy",
            availability="available",
        )
    ]
    mock_unknown_provider.capabilities.return_value = {
        "provision": CapabilityStatus.VERIFIED,
        "exec": CapabilityStatus.UNKNOWN,
        "snapshot": CapabilityStatus.UNSUPPORTED,
        "ssh": CapabilityStatus.TEMPORARILY_UNAVAILABLE,
    }
    mock_unknown_provider.health_check.return_value = {"status": "healthy"}

    manager = SandboxManager(providers={"custom": mock_unknown_provider})
    reports = manager.get_provider_reports(refresh=True)
    assert len(reports) == 1
    caps = reports[0].capabilities
    assert set(caps.values()) == {
        CapabilityStatus.VERIFIED,
        CapabilityStatus.UNKNOWN,
        CapabilityStatus.UNSUPPORTED,
        CapabilityStatus.TEMPORARILY_UNAVAILABLE,
    }


# ---------------------------------------------------------------------------
# Live SmolVM discovery check
# ---------------------------------------------------------------------------


def test_live_smolvm_discovery() -> None:
    """Live check against the host smolvm CLI without mutating any VM state."""
    provider = SmolVMProvider()
    if provider._resolve_binary() is None:
        pytest.skip("smolvm binary not present on host")

    health = provider.health_check()
    assert health["status"] == "healthy"
    caps = provider.capabilities()
    assert caps["exec"] == CapabilityStatus.VERIFIED

    profiles = provider.discover()
    assert len(profiles) >= 1
    assert all(p.provider == "smolvm" for p in profiles)
    assert all(p.isolation_level == "microvm" for p in profiles)
