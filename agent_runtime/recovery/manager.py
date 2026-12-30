"""Failure categorization and bounded recovery decision logic."""

from __future__ import annotations

import logging
from typing import Literal

from agent_runtime.execution.schemas import (
    ExecutionResult,
    RecoveryDecision,
    SubtaskNode,
)

logger = logging.getLogger(__name__)

FailureCategory = Literal[
    "transient_network",
    "sandbox_unresponsive",
    "worker_crash",
    "timeout",
    "permission_denied",
    "destructive_aborted",
    "verification_failed",
    "unknown",
]

_DESTRUCTIVE_MARKERS = (
    "destructive_aborted",
    "destructive command",
    "destructive operation",
    "destructive action",
    "rm -rf",
    "aborted destructive",
)

_PERMISSION_MARKERS = (
    "permission denied",
    "unauthorized",
    "forbidden",
    "approval required",
    "requires approval",
    "awaiting_approval",
    "not authorized",
    "access denied",
    "additional authorization",
    "eacces",
    "eperm",
    "401",
    "403",
)

_VERIFICATION_MARKERS = (
    "verification_failed",
    "verification failed",
    "qa failed",
    "qa_failed",
    "acceptance criteria",
    "checksum mismatch",
    "sha256 mismatch",
    "insufficient_evidence",
)

_TIMEOUT_MARKERS = (
    "timed out",
    "timed_out",
    "timeout",
    "time out",
    "deadline exceeded",
    "etimedout",
)

_SANDBOX_MARKERS = (
    "sandbox unresponsive",
    "sandbox_unresponsive",
    "sandbox unreachable",
    "sandbox lost",
    "sandbox crashed",
    "sandbox_down",
    "heartbeat timeout",
    "missed heartbeat",
    "container not responding",
    "container died",
)

_WORKER_CRASH_MARKERS = (
    "worker_crash",
    "worker crash",
    "worker died",
    "sigkill",
    "sigsegv",
    "oomkilled",
    "out of memory",
    "segfault",
    "process exited unexpectedly",
    "broken pipe",
)

_NETWORK_MARKERS = (
    "transient_network",
    "connection reset",
    "connection refused",
    "connection aborted",
    "econnreset",
    "econnrefused",
    "temporary failure",
    "temporarily unavailable",
    "dns",
    "rate limit",
    "429",
    "502",
    "503",
    "504",
    "network",
    "socket",
    "ssl",
    "tls",
)

_PARTIAL_TX_MARKERS = (
    "partial transaction",
    "partial_transaction",
    "partially applied",
    "half-written",
    "inconsistent state",
    "uncommitted",
    "already applied",
    "uncertain state",
    "non-idempotent",
)


class RecoveryManager:
    """Categorizes execution/QA failures and produces safe RecoveryDecisions."""

    def categorize_failure(
        self,
        subtask: SubtaskNode,
        error: str | None = None,
        result: ExecutionResult | None = None,
    ) -> FailureCategory:
        """Classify a failure into a canonical FailureCategory."""
        parts = [
            error or "",
            subtask.error or "",
            result.error if result is not None and result.error else "",
            result.stderr_tail if result is not None else "",
        ]
        combined = "\n".join(parts).lower()

        if result is not None and result.status == "timed_out":
            return "timeout"

        if subtask.operation_class == "destructive" and (
            any(marker in combined for marker in _DESTRUCTIVE_MARKERS)
            or "aborted" in combined
            or "blocked" in combined
            or "disallowed" in combined
        ):
            return "destructive_aborted"

        if any(marker in combined for marker in _DESTRUCTIVE_MARKERS):
            return "destructive_aborted"

        if any(marker in combined for marker in _PERMISSION_MARKERS):
            return "permission_denied"

        if any(marker in combined for marker in _VERIFICATION_MARKERS):
            return "verification_failed"

        if any(marker in combined for marker in _TIMEOUT_MARKERS):
            return "timeout"

        if any(marker in combined for marker in _SANDBOX_MARKERS):
            return "sandbox_unresponsive"

        if any(marker in combined for marker in _WORKER_CRASH_MARKERS):
            return "worker_crash"

        if any(marker in combined for marker in _NETWORK_MARKERS):
            return "transient_network"

        return "unknown"

    def evaluate_failure(
        self,
        subtask: SubtaskNode,
        error: str | None = None,
        result: ExecutionResult | None = None,
        attempt_count: int | None = None,
        max_retries: int = 2,
        base_delay_sec: float = 1.0,
    ) -> RecoveryDecision:
        """Determine the safest recovery action for a failed subtask."""
        attempts = subtask.attempt_count if attempt_count is None else max(0, attempt_count)
        effective_max_retries = max(0, max_retries)
        effective_base_delay = max(0.0, base_delay_sec)
        category = self.categorize_failure(subtask, error=error, result=result)

        # Safety gate 1: Never auto-retry destructive or external_side_effect operations.
        if subtask.operation_class in ("destructive", "external_side_effect"):
            return RecoveryDecision(
                action="escalate",
                failure_category=category,
                reason=(
                    f"Auto-retry prohibited for operation_class='{subtask.operation_class}' "
                    f"(category={category}). Human review required."
                ),
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        if category == "destructive_aborted":
            return RecoveryDecision(
                action="escalate",
                failure_category=category,
                reason="Destructive operation was aborted; escalating instead of retrying.",
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        # Safety gate 2: Never auto-retry operations requiring additional authorization.
        if category == "permission_denied" or subtask.status == "awaiting_approval":
            return RecoveryDecision(
                action="escalate",
                failure_category=category,
                reason=(
                    "Operation requires additional authorization or approval; "
                    "auto-retry is disabled."
                ),
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        # Safety gate 3: Never auto-retry uncertain partial transactions.
        if self._is_uncertain_partial_transaction(subtask, error=error, result=result):
            return RecoveryDecision(
                action="escalate",
                failure_category=category,
                reason=(
                    "Uncertain partial transaction detected; auto-retry is prohibited "
                    "to prevent duplicate or inconsistent side effects."
                ),
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        # Verification failures require replanning rather than blind retry.
        if category == "verification_failed":
            return RecoveryDecision(
                action="replan",
                failure_category=category,
                reason="QA verification failed; triggering planner feedback loop.",
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        # Recoverable infrastructure / transient failures within retry budget.
        if attempts < effective_max_retries:
            backoff = effective_base_delay * (2**attempts)
            if subtask.checkpoint_id and category in (
                "sandbox_unresponsive",
                "worker_crash",
                "timeout",
            ):
                return RecoveryDecision(
                    action="reallocate_and_resume",
                    failure_category=category,
                    reason=(
                        f"Resuming from checkpoint '{subtask.checkpoint_id}' on a new "
                        f"sandbox/worker after {category} (attempt {attempts + 1}/{effective_max_retries})."
                    ),
                    backoff_seconds=backoff,
                    checkpoint_id=subtask.checkpoint_id,
                )

            return RecoveryDecision(
                action="retry",
                failure_category=category,
                reason=(
                    f"Retrying safe operation ({subtask.operation_class}) after "
                    f"{category} (attempt {attempts + 1}/{effective_max_retries})."
                ),
                backoff_seconds=backoff,
                checkpoint_id=subtask.checkpoint_id,
            )

        # Retry budget exhausted: replan for recoverable task failures, escalate privileged.
        if subtask.operation_class == "privileged":
            return RecoveryDecision(
                action="escalate",
                failure_category=category,
                reason=(
                    f"Privileged subtask exhausted {effective_max_retries} retries "
                    f"({category}); escalating."
                ),
                backoff_seconds=0.0,
                checkpoint_id=subtask.checkpoint_id,
            )

        return RecoveryDecision(
            action="replan",
            failure_category=category,
            reason=(
                f"Retry budget exhausted ({attempts}/{effective_max_retries}) for "
                f"{category}; triggering replan."
            ),
            backoff_seconds=0.0,
            checkpoint_id=subtask.checkpoint_id,
        )

    @staticmethod
    def _is_uncertain_partial_transaction(
        subtask: SubtaskNode,
        error: str | None = None,
        result: ExecutionResult | None = None,
    ) -> bool:
        """Detect whether a failed non-read-only task may have left partial state."""
        if subtask.operation_class == "read_only":
            return False

        combined = "\n".join(
            [
                error or "",
                subtask.error or "",
                result.error if result is not None and result.error else "",
                result.stderr_tail if result is not None else "",
            ]
        ).lower()

        if any(marker in combined for marker in _PARTIAL_TX_MARKERS):
            return True

        if result is not None and result.command_results:
            has_success = any(cmd.exit_code == 0 for cmd in result.command_results)
            has_failure = any(cmd.exit_code != 0 for cmd in result.command_results)
            if has_success and has_failure:
                return True

        return False
