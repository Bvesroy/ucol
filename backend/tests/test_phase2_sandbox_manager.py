"""Phase 2 tests for SandboxManager selection, reservations, conflicts, and stale cleanup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from app.models.execution import ExecutionSessionModel, SandboxReservationModel
from app.models.task import Task
from app.providers.base import SandboxProviderAdapter
from app.schemas.execution import (
    CapabilityStatus,
    ExecutionStatus,
    ExecutionTask,
    ResourceRequirements,
    SandboxProfile,
    WorkerType,
)
from app.services.sandbox_manager import ResourceUnavailableError, SandboxManager


def _make_profile(
    profile_id: str,
    *,
    provider: str = "smolvm",
    os_name: str = "linux",
    cpu_cores: int = 2,
    ram_mb: int = 2048,
    disk_mb: int = 10240,
    isolation_level: str = "microvm",
    network_policy: str = "nat",
    cost_hint: str = "local_free",
    health_status: str = "healthy",
    availability: str = "available",
    exec_cap: CapabilityStatus = CapabilityStatus.VERIFIED,
) -> SandboxProfile:
    return SandboxProfile(
        profile_id=profile_id,
        provider=provider,
        resource_id=profile_id.split(":", 1)[-1],
        os=os_name,
        arch="arm64",
        cpu_cores=cpu_cores,
        ram_mb=ram_mb,
        disk_mb=disk_mb,
        network_policy=network_policy,
        isolation_level=isolation_level,
        capabilities={
            "provision": CapabilityStatus.VERIFIED,
            "exec": exec_cap,
            "snapshot": CapabilityStatus.VERIFIED,
            "ssh": CapabilityStatus.UNSUPPORTED,
        },
        health_status=health_status,
        availability=availability,
        cost_hint=cost_hint,
    )


def _make_manager(profiles: list[SandboxProfile]) -> SandboxManager:
    by_provider: dict[str, list[SandboxProfile]] = {}
    for p in profiles:
        by_provider.setdefault(p.provider, []).append(p)

    adapters: dict[str, SandboxProviderAdapter] = {}
    for prov, items in by_provider.items():
        adapter = MagicMock(spec=SandboxProviderAdapter)
        adapter.discover.return_value = items
        adapter.capabilities.return_value = items[0].capabilities
        adapter.health_check.return_value = {"status": "healthy"}
        adapters[prov] = adapter
    return SandboxManager(providers=adapters)


def _make_task(
    task_id: str = "task-1",
    *,
    os_name: str = "linux",
    cpu_cores: int = 1,
    ram_mb: int = 512,
    disk_mb: int = 1024,
    isolation_level: str = "container_or_microvm",
    network_policy: str = "restricted",
    preferred_provider: str | None = None,
) -> ExecutionTask:
    return ExecutionTask(
        task_id=task_id,
        subtask_id="step-1",
        idempotency_key=f"idem-{task_id}",
        objective="Run test",
        instructions="pytest -v",
        worker_type=WorkerType.SHELL,
        required_tools=["python3"],
        resource_requirements=ResourceRequirements(
            os=os_name,
            cpu_cores=cpu_cores,
            ram_mb=ram_mb,
            disk_mb=disk_mb,
            isolation_level=isolation_level,
            network_policy=network_policy,
        ),
        preferred_provider=preferred_provider,
    )


def _seed_task_and_session(
    db: Session,
    *,
    task_id: str,
    session_id: str,
    status: str = ExecutionStatus.RUNNING.value,
) -> ExecutionSessionModel:
    if db.get(Task, task_id) is None:
        db.add(Task(id=task_id, source="telegram", external_user_id="tg-mgr", input_text="run"))
        db.flush()
    sess = ExecutionSessionModel(
        session_id=session_id,
        task_id=task_id,
        subtask_id="step-1",
        idempotency_key=f"idem-{session_id}",
        worker_type="shell",
        status=status,
        objective="obj",
        instructions="echo hi",
        working_dir="/workspace",
    )
    db.add(sess)
    db.commit()
    return sess


def test_select_sandbox_avoids_over_provisioning_and_prefers_local_free() -> None:
    small_local = _make_profile("smolvm:small", cpu_cores=2, ram_mb=2048, disk_mb=10240, cost_hint="local_free")
    huge_local = _make_profile("smolvm:huge", cpu_cores=16, ram_mb=32768, disk_mb=102400, cost_hint="local_free")
    small_paid = _make_profile(
        "instabox:paid",
        provider="instabox",
        cpu_cores=2,
        ram_mb=2048,
        disk_mb=10240,
        isolation_level="vm",
        cost_hint="cloud_paid",
    )

    manager = _make_manager([huge_local, small_paid, small_local])
    selected = manager.select_sandbox(_make_task(cpu_cores=1, ram_mb=512))
    assert selected.profile_id == "smolvm:small"


def test_select_sandbox_filters_os_cpu_ram_isolation_and_health() -> None:
    wrong_os = _make_profile("smolvm:mac", os_name="macos", cpu_cores=4, ram_mb=4096)
    unhealthy = _make_profile("smolvm:sick", health_status="degraded", cpu_cores=4, ram_mb=4096)
    unsupported = _make_profile("smolvm:noexec", exec_cap=CapabilityStatus.UNSUPPORTED, cpu_cores=4, ram_mb=4096)
    too_small = _make_profile("smolvm:tiny", cpu_cores=1, ram_mb=512)
    container_only = _make_profile("docker:c1", provider="docker", isolation_level="container", cpu_cores=4, ram_mb=4096)
    good_vm = _make_profile("smolvm:good", isolation_level="microvm", cpu_cores=4, ram_mb=4096)

    manager = _make_manager([wrong_os, unhealthy, unsupported, too_small, container_only, good_vm])
    selected = manager.select_sandbox(
        _make_task(cpu_cores=2, ram_mb=2048, isolation_level="microvm")
    )
    assert selected.profile_id == "smolvm:good"


def test_select_sandbox_respects_preferred_provider() -> None:
    smol = _make_profile("smolvm:s1", provider="smolvm", cpu_cores=2, ram_mb=2048, cost_hint="local_free")
    dock = _make_profile(
        "docker:d1",
        provider="docker",
        cpu_cores=2,
        ram_mb=2048,
        isolation_level="container",
        cost_hint="local_free",
    )
    manager = _make_manager([smol, dock])
    selected = manager.select_sandbox(_make_task(preferred_provider="docker"))
    assert selected.profile_id == "docker:d1"


def test_select_sandbox_raises_when_none_satisfy() -> None:
    small = _make_profile("smolvm:small", cpu_cores=1, ram_mb=512)
    manager = _make_manager([small])
    with pytest.raises(ResourceUnavailableError):
        manager.select_sandbox(_make_task(cpu_cores=8, ram_mb=16384))


def test_reservation_conflict_prevention_and_release(db_session: Session) -> None:
    p1 = _make_profile("smolvm:vm1", cpu_cores=2, ram_mb=2048)
    p2 = _make_profile("smolvm:vm2", cpu_cores=4, ram_mb=4096)
    manager = _make_manager([p1, p2])

    _seed_task_and_session(db_session, task_id="t1", session_id="s1")
    _seed_task_and_session(db_session, task_id="t1", session_id="s2")

    # Reserve p1 for s1
    res1 = manager.reserve_sandbox(db_session, "s1", p1)
    assert res1.profile_id == "smolvm:vm1"

    # Idempotent reserve for same session returns existing
    res1_again = manager.reserve_sandbox(db_session, "s1", p1)
    assert res1_again.reservation_id == res1.reservation_id

    # Conflicting reserve for s2 raises ResourceUnavailableError
    with pytest.raises(ResourceUnavailableError) as exc_info:
        manager.reserve_sandbox(db_session, "s2", p1)
    assert exc_info.value.details["conflicting_session_id"] == "s1"

    # select_sandbox with db skips reserved p1 and picks p2
    selected_for_s2 = manager.select_sandbox(_make_task(), db=db_session)
    assert selected_for_s2.profile_id == "smolvm:vm2"

    # Release s1 -> p1 becomes selectable again
    released = manager.release_sandbox(db_session, "s1")
    assert released == 1
    selected_after_release = manager.select_sandbox(_make_task(), db=db_session)
    assert selected_after_release.profile_id == "smolvm:vm1"


def test_cleanup_stale_reservations(db_session: Session) -> None:
    p1 = _make_profile("smolvm:vm1")
    p2 = _make_profile("smolvm:vm2")
    p3 = _make_profile("smolvm:vm3")
    manager = _make_manager([p1, p2, p3])

    _seed_task_and_session(db_session, task_id="t1", session_id="s-expired", status=ExecutionStatus.RUNNING.value)
    _seed_task_and_session(db_session, task_id="t1", session_id="s-terminal", status=ExecutionStatus.SUCCEEDED.value)
    _seed_task_and_session(db_session, task_id="t1", session_id="s-active", status=ExecutionStatus.RUNNING.value)

    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            SandboxReservationModel(
                session_id="s-expired",
                provider="smolvm",
                profile_id="smolvm:vm1",
                sandbox_id="vm1",
                status="reserved",
                lease_expires_at=now - timedelta(minutes=5),
                created_at=now - timedelta(minutes=10),
            ),
            SandboxReservationModel(
                session_id="s-terminal",
                provider="smolvm",
                profile_id="smolvm:vm2",
                sandbox_id="vm2",
                status="reserved",
                lease_expires_at=now + timedelta(minutes=30),
                created_at=now,
            ),
            SandboxReservationModel(
                session_id="s-active",
                provider="smolvm",
                profile_id="smolvm:vm3",
                sandbox_id="vm3",
                status="reserved",
                lease_expires_at=now + timedelta(minutes=30),
                created_at=now,
            ),
        ]
    )
    db_session.commit()

    cleaned = manager.cleanup_stale_reservations(db_session, stale_after_sec=1800)
    assert cleaned == 2

    remaining = (
        db_session.query(SandboxReservationModel)
        .filter(SandboxReservationModel.released_at.is_(None))
        .all()
    )
    assert len(remaining) == 1
    assert remaining[0].session_id == "s-active"
