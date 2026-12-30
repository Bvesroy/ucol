"""Independent QA verifier that validates execution evidence rather than status flags."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from agent_runtime.execution.schemas import (
    Artifact,
    ExecutionResult,
    QAReport,
    QAVerdict,
    SubtaskNode,
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_FAILED_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+(?:tests?\s+)?failed\b", re.IGNORECASE)
_PASSED_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+(?:tests?\s+)?passed\b", re.IGNORECASE)

_LOG_FAILURE_MARKERS = (
    "traceback (most recent call last)",
    "assertionerror",
    "syntaxerror",
    "build failed",
    "compilation failed",
    "npm err!",
    "fatal error",
    "segmentation fault",
)

_LOG_SUCCESS_MARKERS = (
    "build succeeded",
    "compiled successfully",
    "all tests passed",
    "verification passed",
)


class IndependentQAAgent:
    """Verifies subtask execution using concrete artifacts, exit codes, and logs."""

    def verify_subtask(
        self,
        subtask: SubtaskNode,
        result: ExecutionResult,
        logs: dict[str, Any],
        artifacts: list[Artifact],
        expected_workspace_files: dict[str, str] | None = None,
    ) -> QAReport:
        """Independently verify a subtask outcome from execution evidence."""
        checks_passed: list[str] = []
        checks_failed: list[str] = []
        missing_requirements: list[str] = []
        recommendations: list[str] = []
        checked_artifacts: list[str] = []
        hard_failure = False

        # 1. Execution status check (necessary, never sufficient on its own).
        if result.status != "succeeded":
            hard_failure = True
            checks_failed.append(f"execution_status:{result.status}")
            recommendations.append(
                f"Subtask execution ended with status '{result.status}'; inspect error and retry or replan."
            )

        # 2. Process exit code check.
        if result.exit_code is not None:
            if result.exit_code == 0:
                checks_passed.append("exit_code:0")
            else:
                hard_failure = True
                checks_failed.append(f"exit_code:{result.exit_code}")
                recommendations.append(
                    f"Process exited with non-zero code {result.exit_code}."
                )

        # 3. Command results inspection.
        for cmd_res in result.command_results:
            if cmd_res.exit_code == 0:
                checks_passed.append(f"command_passed:{cmd_res.command}")
            else:
                hard_failure = True
                checks_failed.append(
                    f"command_failed:{cmd_res.command}:exit={cmd_res.exit_code}"
                )
                recommendations.append(
                    f"Command '{cmd_res.command}' failed with exit code {cmd_res.exit_code}."
                )

        # 4. Artifact and SHA-256 verification.
        all_artifacts = self._merge_artifacts(artifacts, result.artifacts)
        for artifact in all_artifacts:
            checked_artifacts.append(artifact.path)
            if artifact.size_bytes <= 0:
                hard_failure = True
                checks_failed.append(f"empty_artifact:{artifact.path}")
                recommendations.append(
                    f"Artifact '{artifact.path}' is empty (size_bytes=0)."
                )
            else:
                checks_passed.append(f"artifact_non_empty:{artifact.path}")

            if artifact.sha256:
                if _SHA256_RE.match(artifact.sha256):
                    checks_passed.append(f"artifact_sha256_valid:{artifact.path}")
                else:
                    hard_failure = True
                    checks_failed.append(f"invalid_sha256:{artifact.path}")
                    recommendations.append(
                        f"Artifact '{artifact.path}' has malformed sha256 checksum."
                    )
            else:
                missing_requirements.append(f"Missing sha256 checksum for artifact: {artifact.path}")

        # 5. Expected workspace files & checksums.
        if expected_workspace_files:
            for expected_path, expected_spec in expected_workspace_files.items():
                matched = self._find_matching_artifact(all_artifacts, expected_path)
                if matched is None:
                    hard_failure = True
                    checks_failed.append(f"missing_expected_file:{expected_path}")
                    missing_requirements.append(
                        f"Expected workspace file not produced: {expected_path}"
                    )
                    recommendations.append(
                        f"Ensure '{expected_path}' is generated and captured as an artifact."
                    )
                    continue

                if expected_spec and _SHA256_RE.match(expected_spec):
                    if matched.sha256.lower() == expected_spec.lower():
                        checks_passed.append(f"expected_sha256_matched:{expected_path}")
                    else:
                        hard_failure = True
                        checks_failed.append(f"sha256_mismatch:{expected_path}")
                        recommendations.append(
                            f"SHA-256 mismatch for '{expected_path}'."
                        )
                elif expected_spec and matched.preview is not None:
                    if expected_spec in matched.preview:
                        checks_passed.append(f"expected_content_matched:{expected_path}")
                    else:
                        hard_failure = True
                        checks_failed.append(f"content_mismatch:{expected_path}")
                        recommendations.append(
                            f"Content of '{expected_path}' did not match expected output."
                        )

        # 6. Build / test output inspection in logs.
        combined_logs = self._collect_log_text(logs, result)
        if combined_logs:
            lowered_logs = combined_logs.lower()
            failed_match = _FAILED_COUNT_RE.search(combined_logs)
            if failed_match:
                hard_failure = True
                checks_failed.append(f"tests_failed:{failed_match.group(1)}")
                recommendations.append("Fix failing tests reported in execution logs.")
            elif any(marker in lowered_logs for marker in _LOG_FAILURE_MARKERS):
                hard_failure = True
                checks_failed.append("log_error_detected")
                recommendations.append("Resolve build/runtime errors detected in logs.")

            passed_match = _PASSED_COUNT_RE.search(combined_logs)
            if passed_match:
                checks_passed.append(f"tests_passed:{passed_match.group(1)}")
            if any(marker in lowered_logs for marker in _LOG_SUCCESS_MARKERS):
                checks_passed.append("log_success_marker")

        # 7. Acceptance criteria coverage.
        if subtask.acceptance_criteria:
            evidence_corpus = self._build_evidence_corpus(
                combined_logs=combined_logs,
                all_artifacts=all_artifacts,
                result=result,
                logs=logs,
            )
            for criterion in subtask.acceptance_criteria:
                if self._criterion_supported(criterion, evidence_corpus):
                    checks_passed.append(f"criterion_met:{criterion}")
                else:
                    missing_requirements.append(f"Unverified acceptance criterion: {criterion}")

        # 8. Determine final verdict (never trust result.status == "succeeded" alone).
        verdict = self._determine_verdict(
            result=result,
            hard_failure=hard_failure,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            missing_requirements=missing_requirements,
        )

        if verdict == "INSUFFICIENT_EVIDENCE":
            recommendations.append(
                "Capture exit codes, command results, logs, or checksummed artifacts before marking complete."
            )

        evidence_summary = (
            f"verdict={verdict}; status={result.status}; exit_code={result.exit_code}; "
            f"commands={len(result.command_results)}; artifacts={len(all_artifacts)}; "
            f"passed={len(checks_passed)}; failed={len(checks_failed)}; "
            f"missing={len(missing_requirements)}"
        )

        return QAReport(
            task_id=subtask.task_id or result.task_id,
            subtask_id=subtask.subtask_id,
            verdict=verdict,
            checked_artifacts=checked_artifacts,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            missing_requirements=missing_requirements,
            evidence_summary=evidence_summary,
            recommendations=recommendations,
            created_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _merge_artifacts(
        artifacts: list[Artifact],
        result_artifacts: list[Artifact],
    ) -> list[Artifact]:
        seen: set[tuple[str, str]] = set()
        merged: list[Artifact] = []
        for item in [*artifacts, *result_artifacts]:
            key = (item.artifact_id, item.path)
            if key not in seen:
                seen.add(key)
                merged.append(item)
        return merged

    @staticmethod
    def _find_matching_artifact(
        artifacts: list[Artifact],
        expected_path: str,
    ) -> Artifact | None:
        normalized_expected = expected_path.strip().lstrip("./")
        for artifact in artifacts:
            normalized_actual = artifact.path.strip().lstrip("./")
            if normalized_actual == normalized_expected or normalized_actual.endswith(
                "/" + normalized_expected
            ):
                return artifact
        return None

    @staticmethod
    def _collect_log_text(logs: dict[str, Any], result: ExecutionResult) -> str:
        chunks: list[str] = []
        for key in ("stdout", "stderr", "build_output", "test_output", "output", "summary"):
            val = logs.get(key)
            if isinstance(val, str) and val.strip():
                chunks.append(val.strip())
        if result.stdout_tail.strip():
            chunks.append(result.stdout_tail.strip())
        if result.stderr_tail.strip():
            chunks.append(result.stderr_tail.strip())
        for cmd in result.command_results:
            if cmd.stdout_tail.strip():
                chunks.append(cmd.stdout_tail.strip())
            if cmd.stderr_tail.strip():
                chunks.append(cmd.stderr_tail.strip())
        return "\n".join(chunks)

    @staticmethod
    def _build_evidence_corpus(
        *,
        combined_logs: str,
        all_artifacts: list[Artifact],
        result: ExecutionResult,
        logs: dict[str, Any],
    ) -> str:
        parts = [combined_logs]
        for artifact in all_artifacts:
            parts.append(artifact.path)
            if artifact.preview:
                parts.append(artifact.preview)
        for cmd in result.command_results:
            parts.append(cmd.command)
        criteria_log = logs.get("acceptance_criteria")
        if isinstance(criteria_log, (list, dict, str)):
            parts.append(str(criteria_log))
        return "\n".join(parts).lower()

    @staticmethod
    def _criterion_supported(criterion: str, evidence_corpus: str) -> bool:
        if not evidence_corpus.strip():
            return False
        tokens = [
            tok for tok in re.findall(r"[a-z0-9_./-]+", criterion.lower()) if len(tok) >= 3
        ]
        if not tokens:
            return criterion.lower().strip() in evidence_corpus
        matched = sum(1 for tok in tokens if tok in evidence_corpus)
        return matched >= max(1, (len(tokens) + 1) // 2)

    @staticmethod
    def _determine_verdict(
        *,
        result: ExecutionResult,
        hard_failure: bool,
        checks_passed: list[str],
        checks_failed: list[str],
        missing_requirements: list[str],
    ) -> QAVerdict:
        if hard_failure or checks_failed:
            return "VERIFICATION_FAILED"

        if not checks_passed:
            return "INSUFFICIENT_EVIDENCE"

        if missing_requirements:
            return "VERIFIED_PARTIAL"

        if result.status == "succeeded":
            return "VERIFIED_SUCCESS"

        return "VERIFICATION_FAILED"
