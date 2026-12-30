"""Phase 3 regression tests for Phase 2 blockers (SmolVM probing, Instabox profile selection, Artifact SHA-256)."""

from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.models.execution import ExecutionSessionModel
from app.models.task import Task
from app.providers.instabox_provider import InstaboxProvider
from app.providers.smolvm_provider import SmolVMProvider
from app.schemas.execution import CapabilityStatus
from app.services import execution_service


def test_smolvm_capabilities_probed_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = SmolVMProvider()
    monkeypatch.setattr(provider, "_resolve_binary", lambda: "/usr/local/bin/smolvm")

    def fake_run_cli(args: list[str], *, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["machine", "ls"]:
            return subprocess.CompletedProcess(args, 0, "[]", "")
        if args[:2] == ["machine", "create"]:
            return subprocess.CompletedProcess(args, 0, "help", "")
        if args[:2] == ["machine", "exec"]:
            return subprocess.CompletedProcess(args, 0, "help", "")
        if args[:2] == ["machine", "checkpoint"]:
            return subprocess.CompletedProcess(args, 2, "", "error: unrecognized subcommand 'checkpoint'")
        if args[:2] == ["machine", "ssh-config"]:
            raise subprocess.TimeoutExpired(args, timeout_sec)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(provider, "_run_cli", fake_run_cli)
    caps = provider.capabilities()
    assert caps["provision"] == CapabilityStatus.VERIFIED
    assert caps["exec"] == CapabilityStatus.VERIFIED
    assert caps["snapshot"] == CapabilityStatus.UNSUPPORTED
    assert caps["ssh"] == CapabilityStatus.UNKNOWN


def test_instabox_requires_explicit_profile_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INSTABOX_API_KEY", raising=False)
    monkeypatch.delenv("INSTABOX_PROFILE", raising=False)

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "101424.key").write_text("ibk_secret_101424\n", encoding="utf-8")
    (profiles_dir / "110462.key").write_text("ibk_secret_110462\n", encoding="utf-8")

    # Without explicit profile_id, never auto-pick first .key file
    p_default = InstaboxProvider(profiles_dir=profiles_dir)
    assert p_default._resolve_profile_key_env() is None

    # Path traversal in profile_id is rejected
    p_trav = InstaboxProvider(profiles_dir=profiles_dir, profile_id="../101424")
    assert p_trav._resolve_profile_key_env() is None

    # Explicit profile_id maps to exact .key file
    p_explicit = InstaboxProvider(profiles_dir=profiles_dir, profile_id="110462")
    env = p_explicit._resolve_profile_key_env()
    assert env is not None
    assert env["INSTABOX_API_KEY"] == "ibk_secret_110462"


def test_artifact_integrity_verification_rejects_mismatch_and_tampering(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_service, "ARTIFACTS_BASE_DIR", tmp_path / "artifacts")

    task = Task(
        id="t-art-1",
        source="api",
        external_user_id="u1",
        input_text="test",
        idempotency_key="idem-art-1",
    )
    session = ExecutionSessionModel(
        session_id="s-art-1",
        task_id="t-art-1",
        subtask_id="sub-1",
        idempotency_key="exec-art-1",
        sandbox_id="smolvm:bves",
        provider="smolvm",
        worker_type="shell",
        status="succeeded",
        objective="Verify artifact integrity",
        instructions="echo hi",
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(session)
    db_session.commit()

    # 1. Mismatched declared SHA-256 is rejected at persistence time
    bad_item = SimpleNamespace(
        path="hello.txt",
        content=b"hello world",
        sha256="0" * 64,
        size_bytes=11,
        content_type="text/plain",
        preview="hello world",
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        execution_service._persist_artifacts(db_session, "s-art-1", "t-art-1", [bad_item])

    # 2. Valid SHA-256 persists and passes get_artifact
    valid_bytes = b"verified artifact bytes"
    valid_sha = hashlib.sha256(valid_bytes).hexdigest()
    good_item = SimpleNamespace(
        path="verified.txt",
        content=valid_bytes,
        sha256=valid_sha,
        size_bytes=len(valid_bytes),
        content_type="text/plain",
        preview="verified",
    )
    saved = execution_service._persist_artifacts(db_session, "s-art-1", "t-art-1", [good_item])
    db_session.commit()
    assert len(saved) == 1
    fetched = execution_service.get_artifact(db_session, "s-art-1", saved[0].artifact_id)
    assert fetched.sha256 == valid_sha

    # 3. On-disk tampering is detected on get_artifact
    on_disk = tmp_path / "artifacts" / "s-art-1" / "verified.txt"
    on_disk.write_bytes(b"tampered bytes")
    with pytest.raises(ValueError, match="integrity check failed"):
        execution_service.get_artifact(db_session, "s-art-1", saved[0].artifact_id)
