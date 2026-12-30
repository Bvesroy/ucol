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
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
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

    def verify_multi_repo_delivery(
        self,
        *,
        task_id: str,
        subtask: SubtaskNode,
        result: ExecutionResult,
        workspace_diffs: dict[str, dict[str, Any]],
        expected_repo_branches: dict[str, str],
        expected_changed_files: dict[str, list[str]] | None = None,
        logs: dict[str, Any] | None = None,
        artifacts: list[Artifact] | None = None,
    ) -> QAReport:
        """Independently verify a multi-repo delivery using diffs, branches, commits, and test/exit evidence."""
        checks_passed: list[str] = []
        checks_failed: list[str] = []
        missing_requirements: list[str] = []
        recommendations: list[str] = []
        checked_artifacts: list[str] = []
        hard_failure = False

        resolved_logs = logs or {}
        resolved_artifacts = artifacts or []

        # 1. Execution status & exit/command evidence.
        has_test_or_exit_evidence = False
        if result.status != "succeeded":
            hard_failure = True
            checks_failed.append(f"execution_status:{result.status}")
            recommendations.append(
                f"Subtask execution ended with status '{result.status}'; inspect error and retry."
            )

        if result.exit_code is not None:
            if result.exit_code == 0:
                checks_passed.append("exit_code:0")
                has_test_or_exit_evidence = True
            else:
                hard_failure = True
                checks_failed.append(f"exit_code:{result.exit_code}")
                recommendations.append(
                    f"Process exited with non-zero code {result.exit_code}."
                )

        for cmd_res in result.command_results:
            if cmd_res.exit_code == 0:
                checks_passed.append(f"command_passed:{cmd_res.command}")
                has_test_or_exit_evidence = True
            else:
                hard_failure = True
                checks_failed.append(
                    f"command_failed:{cmd_res.command}:exit={cmd_res.exit_code}"
                )
                recommendations.append(
                    f"Command '{cmd_res.command}' failed with exit code {cmd_res.exit_code}."
                )

        # 2. Artifacts verification (when provided).
        all_artifacts = self._merge_artifacts(resolved_artifacts, result.artifacts)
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
                missing_requirements.append(
                    f"Missing sha256 checksum for artifact: {artifact.path}"
                )

        # 3. Logs & test output verification.
        combined_logs = self._collect_log_text(resolved_logs, result)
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
                has_test_or_exit_evidence = True
            if any(marker in lowered_logs for marker in _LOG_SUCCESS_MARKERS):
                checks_passed.append("log_success_marker")
                has_test_or_exit_evidence = True

        # 4. Multi-repo workspace diff verification.
        if not expected_repo_branches:
            missing_requirements.append("No expected repository branches specified.")

        for repo_id, expected_branch in expected_repo_branches.items():
            diff_data = workspace_diffs.get(repo_id)
            if not isinstance(diff_data, dict):
                hard_failure = True
                checks_failed.append(f"missing_repo_diff:{repo_id}")
                missing_requirements.append(
                    f"Missing workspace diff for repository '{repo_id}'."
                )
                recommendations.append(
                    f"Collect workspace diff for '{repo_id}' before QA verification."
                )
                continue

            # 4a. Branch check.
            actual_branch = str(
                diff_data.get("branch") or diff_data.get("working_branch") or ""
            ).strip()
            if not actual_branch:
                hard_failure = True
                checks_failed.append(f"missing_branch:{repo_id}")
                missing_requirements.append(
                    f"Workspace diff for '{repo_id}' is missing branch metadata."
                )
            elif actual_branch != expected_branch:
                hard_failure = True
                checks_failed.append(
                    f"branch_mismatch:{repo_id}:expected={expected_branch}:actual={actual_branch}"
                )
                recommendations.append(
                    f"Ensure '{repo_id}' is on branch '{expected_branch}' (found '{actual_branch}')."
                )
            else:
                checks_passed.append(f"repo_branch_matched:{repo_id}:{actual_branch}")

            # 4b. Head commit check.
            head_commit = str(diff_data.get("head_commit") or "").strip()
            if self._is_valid_commit_sha(head_commit):
                checks_passed.append(f"repo_head_commit_valid:{repo_id}")
            else:
                hard_failure = True
                checks_failed.append(f"invalid_head_commit:{repo_id}")
                recommendations.append(
                    f"Ensure '{repo_id}' has a valid non-zero head_commit SHA."
                )

            # 4c. Non-empty changed_files / diff check.
            changed_files = self._extract_changed_files(diff_data)
            diff_text = str(diff_data.get("diff") or "").strip()
            if not changed_files and not diff_text:
                hard_failure = True
                checks_failed.append(f"empty_diff:{repo_id}")
                recommendations.append(
                    f"Workspace diff for '{repo_id}' is empty; verify changes were produced."
                )
            elif not changed_files:
                hard_failure = True
                checks_failed.append(f"empty_changed_files:{repo_id}")
                recommendations.append(
                    f"Workspace diff for '{repo_id}' has no changed_files entries."
                )
            else:
                checks_passed.append(
                    f"repo_changed_files_non_empty:{repo_id}:{len(changed_files)}"
                )

                # 4d. Expected changed files check (if specified for this repo).
                if expected_changed_files and repo_id in expected_changed_files:
                    for exp_file in expected_changed_files[repo_id]:
                        if any(
                            self._matches_expected_path(actual, exp_file)
                            for actual in changed_files
                        ):
                            checks_passed.append(
                                f"expected_changed_file:{repo_id}:{exp_file}"
                            )
                        else:
                            hard_failure = True
                            checks_failed.append(
                                f"missing_expected_changed_file:{repo_id}:{exp_file}"
                            )
                            missing_requirements.append(
                                f"Expected changed file '{exp_file}' missing in '{repo_id}'."
                            )

        # 5. Require test or exit evidence (cannot pass on diff alone).
        if not has_test_or_exit_evidence:
            missing_requirements.append(
                "Missing test output or exit code evidence for multi-repo delivery."
            )
            recommendations.append(
                "Capture exit_code=0, command_results, or test pass logs for multi-repo verification."
            )

        # 6. Determine verdict.
        if hard_failure or checks_failed:
            verdict: QAVerdict = "VERIFICATION_FAILED"
        elif not checks_passed or not has_test_or_exit_evidence:
            verdict = "INSUFFICIENT_EVIDENCE"
        elif missing_requirements:
            verdict = "VERIFIED_PARTIAL"
        elif result.status == "succeeded":
            verdict = "VERIFIED_SUCCESS"
        else:
            verdict = "VERIFICATION_FAILED"

        evidence_summary = (
            f"verdict={verdict}; repos={len(expected_repo_branches)}; "
            f"diffs={len(workspace_diffs)}; status={result.status}; "
            f"exit_code={result.exit_code}; passed={len(checks_passed)}; "
            f"failed={len(checks_failed)}; missing={len(missing_requirements)}"
        )

        return QAReport(
            task_id=task_id or subtask.task_id or result.task_id,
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
    def _is_valid_commit_sha(commit_sha: str) -> bool:
        if not commit_sha or not _COMMIT_SHA_RE.match(commit_sha):
            return False
        return set(commit_sha.lower()) != {"0"}

    @staticmethod
    def _extract_changed_files(diff_data: dict[str, Any]) -> list[str]:
        raw_files = diff_data.get("changed_files")
        files: list[str] = []
        if isinstance(raw_files, list):
            for entry in raw_files:
                if isinstance(entry, str) and entry.strip():
                    files.append(entry.strip())
                elif isinstance(entry, dict):
                    path = str(entry.get("path") or "").strip()
                    if path:
                        files.append(path)
        if not files and isinstance(diff_data.get("diff"), str):
            for match in _DIFF_FILE_RE.finditer(diff_data["diff"]):
                b_path = match.group(2).strip()
                if b_path and b_path != "/dev/null":
                    files.append(b_path)
        return files

    @staticmethod
    def _matches_expected_path(actual_path: str, expected_path: str) -> bool:
        norm_actual = actual_path.strip().lstrip("./")
        norm_expected = expected_path.strip().lstrip("./")
        return norm_actual == norm_expected or norm_actual.endswith("/" + norm_expected)
