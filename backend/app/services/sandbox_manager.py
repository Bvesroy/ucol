"""Sandbox provider registry, capability discovery, selection scoring, and reservations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.execution import ExecutionSessionModel, SandboxReservationModel
from app.providers.base import SandboxProviderAdapter
from app.schemas.execution import (
    CapabilityStatus,
    ExecutionStatus,
    ExecutionTask,
    ProviderCapabilityReport,
    SandboxProfile,
)

logger = logging.getLogger(__name__)

_TERMINAL_SESSION_STATUSES = {
    ExecutionStatus.SUCCEEDED.value,
    ExecutionStatus.FAILED.value,
    ExecutionStatus.CANCELLED.value,
    ExecutionStatus.TIMED_OUT.value,
}

_ACTIVE_RESERVATION_STATUSES = {"reserved", "active"}

_COST_HINT_PENALTY: dict[str, float] = {
    "local_free": 0.0,
    "free": 0.0,
    "low": 1.0,
    "medium": 3.0,
    "cloud_paid": 5.0,
    "paid": 5.0,
    "high": 6.0,
}

_ISOLATION_RANK: dict[str, int] = {
    "none": 0,
    "process": 1,
    "container": 2,
    "container_or_microvm": 2,
    "microvm": 3,
    "vm": 4,
}


def utcnow() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ResourceUnavailableError(Exception):
    """Raised when no suitable sandbox resource is available or a reservation conflicts."""

    def __init__(
        self,
        message: str,
        code: str = "resource_unavailable",
        details: Any = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        super().__init__(self.message)


def _build_default_providers() -> dict[str, SandboxProviderAdapter]:
    """Instantiate built-in sandbox providers, skipping any unavailable modules."""
    providers: dict[str, SandboxProviderAdapter] = {}
    candidates = [
        ("smolvm", "app.providers.smolvm_provider", "SmolVMProvider"),
        ("instabox", "app.providers.instabox_provider", "InstaboxProvider"),
        ("altare", "app.providers.altare_provider", "AltareProvider"),
        ("docker", "app.providers.docker_provider", "DockerProvider"),
    ]
    for name, module_path, cls_name in candidates:
        try:
            module = __import__(module_path, fromlist=[cls_name])
            cls = getattr(module, cls_name)
            providers[name] = cls()
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.warning("Could not register default provider '%s': %s", name, exc)
    return providers


class SandboxManager:
    """Manages sandbox providers, discovery, selection scoring, and DB reservations."""

    def __init__(
        self,
        providers: dict[str, SandboxProviderAdapter] | None = None,
    ) -> None:
        self._providers: dict[str, SandboxProviderAdapter] = (
            dict(providers) if providers is not None else _build_default_providers()
        )
        self._profile_cache: list[SandboxProfile] = []

    def register_provider(self, name: str, adapter: SandboxProviderAdapter) -> None:
        """Register or replace a sandbox provider adapter."""
        self._providers[name] = adapter
        self._profile_cache = []

    def get_provider(self, name: str) -> SandboxProviderAdapter:
        """Return a registered provider adapter or raise ResourceUnavailableError."""
        adapter = self._providers.get(name)
        if adapter is None:
            raise ResourceUnavailableError(
                f"Sandbox provider '{name}' is not registered",
                details={"provider": name, "available_providers": sorted(self._providers)},
            )
        return adapter

    @property
    def provider_names(self) -> list[str]:
        """Return registered provider names."""
        return list(self._providers.keys())

    def discover_all(self, refresh: bool = False) -> list[SandboxProfile]:
        """Discover sandbox profiles across all registered providers."""
        if self._profile_cache and not refresh:
            return list(self._profile_cache)

        discovered: list[SandboxProfile] = []
        for name, adapter in self._providers.items():
            try:
                profiles = adapter.discover()
                discovered.extend(profiles)
            except Exception as exc:
                logger.warning("Provider '%s' discovery failed: %s", name, exc)

        self._profile_cache = discovered
        return list(discovered)

    def list_profiles(
        self,
        provider: str | None = None,
        refresh: bool = False,
    ) -> list[SandboxProfile]:
        """List discovered profiles, optionally filtered by provider name."""
        profiles = self.discover_all(refresh=refresh)
        if provider:
            return [p for p in profiles if p.provider == provider]
        return profiles

    def get_provider_reports(self, refresh: bool = False) -> list[ProviderCapabilityReport]:
        """Return capability and health reports for every registered provider."""
        profiles = self.discover_all(refresh=refresh)
        reports: list[ProviderCapabilityReport] = []
        for name, adapter in self._providers.items():
            try:
                caps = adapter.capabilities()
            except Exception as exc:
                logger.warning("Provider '%s' capabilities() failed: %s", name, exc)
                caps = {}
            try:
                health = adapter.health_check()
                health_status = str(health.get("status", "unknown"))
            except Exception as exc:
                logger.warning("Provider '%s' health_check() failed: %s", name, exc)
                health = {"status": "temporarily_unavailable", "error": str(exc)}
                health_status = "temporarily_unavailable"

            count = sum(1 for p in profiles if p.provider == name)
            reports.append(
                ProviderCapabilityReport(
                    provider=name,
                    health_status=health_status,
                    capabilities=caps,
                    profiles_count=count,
                    details=health,
                )
            )
        return reports

    @staticmethod
    def _is_isolation_compatible(required: str, actual: str) -> bool:
        req_norm = required.lower().strip()
        act_norm = actual.lower().strip()
        if req_norm in {"any", "*"}:
            return True
        if req_norm == "container_or_microvm":
            return act_norm in {"container", "microvm", "vm", "container_or_microvm"}
        return _ISOLATION_RANK.get(act_norm, 0) >= _ISOLATION_RANK.get(req_norm, 0)

    @staticmethod
    def _is_network_compatible(required: str, actual: str) -> bool:
        req_norm = required.lower().strip()
        act_norm = actual.lower().strip()
        if req_norm in {"any", "*"}:
            return True
        if req_norm == "none":
            return act_norm in {"none", "isolated", "restricted"}
        if req_norm == "restricted":
            return act_norm in {"none", "isolated", "restricted", "nat"}
        return True

    @staticmethod
    def _score_profile(profile: SandboxProfile, task: ExecutionTask) -> float:
        """Compute selection penalty score (lower is better; avoids over-provisioning)."""
        reqs = task.resource_requirements
        score = 0.0

        # Penalize over-provisioning (normalized excess capacity)
        cpu_excess = (profile.cpu_cores - reqs.cpu_cores) / max(reqs.cpu_cores, 1)
        ram_excess = (profile.ram_mb - reqs.ram_mb) / max(reqs.ram_mb, 1)
        disk_excess = (profile.disk_mb - reqs.disk_mb) / max(reqs.disk_mb, 1)
        score += cpu_excess * 2.0 + ram_excess * 1.5 + disk_excess * 0.5

        # Cost hint
        cost_key = (profile.cost_hint or "medium").lower()
        score += _COST_HINT_PENALTY.get(cost_key, 2.5)

        # Preferred provider bonus
        if task.preferred_provider:
            if profile.provider == task.preferred_provider:
                score -= 10.0
            else:
                score += 5.0

        # Network policy exact match bonus
        req_net = reqs.network_policy.lower()
        act_net = profile.network_policy.lower()
        if req_net == act_net:
            score -= 1.0
        elif req_net == "restricted" and act_net == "nat":
            score += 0.5

        # Isolation match
        req_iso = reqs.isolation_level.lower()
        act_iso = profile.isolation_level.lower()
        if req_iso == act_iso:
            score -= 1.0

        # Duration / timeout affinity: long jobs favor VM/persistent sandboxes
        if reqs.timeout_sec > 600 and act_iso in {"microvm", "vm"}:
            score -= 1.5
        elif reqs.timeout_sec <= 600 and profile.provider in {"smolvm", "docker"}:
            score -= 0.5

        # Capability verification bonus
        exec_cap = profile.capabilities.get("exec")
        prov_cap = profile.capabilities.get("provision")
        if exec_cap == CapabilityStatus.VERIFIED:
            score -= 3.0
        elif exec_cap == CapabilityStatus.TEMPORARILY_UNAVAILABLE:
            score += 20.0
        elif exec_cap == CapabilityStatus.UNSUPPORTED:
            score += 50.0
        if prov_cap == CapabilityStatus.VERIFIED:
            score -= 1.0

        # Required tools check if profile metadata advertises tools
        if task.required_tools:
            if "python" in " ".join(task.required_tools).lower() and profile.provider in {
                "smolvm",
                "docker",
                "instabox",
                "altare",
            }:
                score -= 0.2

        return score

    def select_sandbox(
        self,
        task: ExecutionTask,
        db: Session | None = None,
        refresh: bool = False,
    ) -> SandboxProfile:
        """Select the smallest sufficient healthy SandboxProfile for the given task."""
        profiles = self.discover_all(refresh=refresh)
        if not profiles:
            raise ResourceUnavailableError(
                "No sandbox profiles discovered across registered providers",
                details={"providers": sorted(self._providers)},
            )

        reserved_profile_ids: set[str] = set()
        if db is not None:
            active_rows = (
                db.execute(
                    select(SandboxReservationModel).where(
                        SandboxReservationModel.status.in_(_ACTIVE_RESERVATION_STATUSES),
                        SandboxReservationModel.released_at.is_(None),
                    )
                )
                .scalars()
                .all()
            )
            reserved_profile_ids = {row.profile_id for row in active_rows}

        reqs = task.resource_requirements
        candidates: list[SandboxProfile] = []
        for profile in profiles:
            if profile.profile_id in reserved_profile_ids:
                continue
            if profile.health_status.lower() not in {"healthy", "ok", "available"}:
                continue
            if profile.availability.lower() not in {"available", "ready", "idle"}:
                continue
            if profile.capabilities.get("exec") == CapabilityStatus.UNSUPPORTED:
                continue
            if profile.os.lower() != reqs.os.lower():
                continue
            if profile.cpu_cores < reqs.cpu_cores:
                continue
            if profile.ram_mb < reqs.ram_mb:
                continue
            if profile.disk_mb < reqs.disk_mb:
                continue
            if not self._is_isolation_compatible(reqs.isolation_level, profile.isolation_level):
                continue
            if not self._is_network_compatible(reqs.network_policy, profile.network_policy):
                continue
            candidates.append(profile)

        if not candidates:
            raise ResourceUnavailableError(
                "No healthy unreserved sandbox satisfies task resource requirements",
                details={
                    "required": reqs.model_dump(),
                    "preferred_provider": task.preferred_provider,
                    "discovered_count": len(profiles),
                    "reserved_count": len(reserved_profile_ids),
                },
            )

        candidates.sort(key=lambda p: (self._score_profile(p, task), p.cpu_cores, p.ram_mb, p.disk_mb, p.profile_id))
        return candidates[0]

    def reserve_sandbox(
        self,
        db: Session,
        session_id: str,
        profile: SandboxProfile,
        lease_sec: int = 1800,
    ) -> SandboxReservationModel:
        """Reserve a sandbox profile for a session, preventing concurrent conflicts."""
        existing = (
            db.execute(
                select(SandboxReservationModel).where(
                    SandboxReservationModel.profile_id == profile.profile_id,
                    SandboxReservationModel.status.in_(_ACTIVE_RESERVATION_STATUSES),
                    SandboxReservationModel.released_at.is_(None),
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            if existing.session_id == session_id:
                return existing
            raise ResourceUnavailableError(
                f"Sandbox profile '{profile.profile_id}' is already reserved by session '{existing.session_id}'",
                details={
                    "profile_id": profile.profile_id,
                    "conflicting_session_id": existing.session_id,
                },
            )

        now = utcnow()
        reservation = SandboxReservationModel(
            session_id=session_id,
            provider=profile.provider,
            profile_id=profile.profile_id,
            sandbox_id=profile.resource_id,
            status="reserved",
            lease_expires_at=now + timedelta(seconds=max(lease_sec, 1)),
            created_at=now,
            updated_at=now,
        )
        db.add(reservation)
        db.commit()
        db.refresh(reservation)
        return reservation

    def release_sandbox(self, db: Session, session_id: str) -> int:
        """Release all active sandbox reservations held by a session."""
        rows = (
            db.execute(
                select(SandboxReservationModel).where(
                    SandboxReservationModel.session_id == session_id,
                    SandboxReservationModel.status.in_(_ACTIVE_RESERVATION_STATUSES),
                    SandboxReservationModel.released_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0

        now = utcnow()
        for row in rows:
            row.status = "released"
            row.released_at = now
            row.updated_at = now
        db.commit()
        return len(rows)

    def cleanup_stale_reservations(
        self,
        db: Session,
        stale_after_sec: int = 1800,
    ) -> int:
        """Release reservations whose lease/age expired or whose session is terminal."""
        now = utcnow()
        cutoff = now - timedelta(seconds=max(stale_after_sec, 0))
        active_rows = (
            db.execute(
                select(SandboxReservationModel).where(
                    SandboxReservationModel.status.in_(_ACTIVE_RESERVATION_STATUSES),
                    SandboxReservationModel.released_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        if not active_rows:
            return 0

        session_ids = {row.session_id for row in active_rows}
        sessions = (
            db.execute(
                select(ExecutionSessionModel).where(
                    ExecutionSessionModel.session_id.in_(session_ids)
                )
            )
            .scalars()
            .all()
        )
        session_status_map = {s.session_id: s.status for s in sessions}

        cleaned = 0
        for row in active_rows:
            created = _as_utc(row.created_at)
            lease_exp = _as_utc(row.lease_expires_at)
            sess_status = session_status_map.get(row.session_id)

            is_terminal = sess_status in _TERMINAL_SESSION_STATUSES
            is_expired = (lease_exp is not None and lease_exp <= now) or (
                created is not None and created <= cutoff
            )
            if is_terminal or is_expired:
                row.status = "expired" if is_expired and not is_terminal else "released"
                row.released_at = now
                row.updated_at = now
                cleaned += 1

        if cleaned:
            db.commit()
        return cleaned
