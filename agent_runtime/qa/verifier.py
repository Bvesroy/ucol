"""Independent QA verifier that validates execution evidence rather than status flags."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from agent_runtime.execution.schemas import (
    Artifact,
    ExecutionResult,
    QAReport,
    QAVerdict,
    SubtaskNode,
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_FULL_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
_FAILED_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+(?:tests?\s+)?failed\b", re.IGNORECASE)
_PASSED_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+(?:tests?\s+)?passed\b", re.IGNORECASE)
_SKIPPED_COUNT_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:tests?\s+)?(?:skipped|xfailed|deselected)\b",
    re.IGNORECASE,
)
_NO_TESTS_RE = re.compile(
    r"\b(?:no tests ran|0 tests? ran|collected 0 items)\b",
    re.IGNORECASE,
)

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


class RepositoryEvidence(BaseModel):
    """Explicit per-repository execution, git, test, and artifact evidence."""

    repo_id: str
    workspace_id: str = ""
    branch: str = ""
    commit_sha: str = ""
    base_commit_sha: str = ""
    changed_files: list[str] = Field(default_factory=list)
    diff: str = ""
    test_commands: list[str] = Field(default_factory=list)
    exit_codes: list[int] | dict[str, int] = Field(default_factory=list)
    logs: str | dict[str, Any] = ""
    artifacts: list[Artifact] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    expected_branch: str = ""
    expected_commit_sha: str = ""
    waived_tests: list[str] = Field(default_factory=list)
    diff_waived: bool = False
    waived_reason: str = ""


class IndependentQAAgent:
    """Verifies subtask and multi-repo execution using concrete artifacts, exit codes, and logs."""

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

        # 4. Artifact and SHA-256 provenance verification.
        all_artifacts = self._merge_artifacts(artifacts, result.artifacts)
        for artifact in all_artifacts:
            checked_artifacts.append(artifact.path)
            if self._verify_artifact_integrity(
                artifact=artifact,
                scope_prefix="",
                checks_passed=checks_passed,
                checks_failed=checks_failed,
                missing_requirements=missing_requirements,
                recommendations=recommendations,
            ):
                hard_failure = True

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
                    if not self._is_artifact_integrity_proven(matched):
                        missing_requirements.append(
                            f"Expected file '{expected_path}' lacks verified integrity provenance."
                        )
                    elif matched.sha256.lower() == expected_spec.lower():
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
                "Capture exit codes, command results, logs, or verified artifacts before marking complete."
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

    def verify_multi_repo_delivery(
        self,
        required_repos: list[str] | dict[str, dict[str, Any]] | None = None,
        repo_evidence: dict[str, RepositoryEvidence | dict[str, Any]] | None = None,
        *,
        task_id: str = "",
        subtask: SubtaskNode | None = None,
        result: ExecutionResult | None = None,
        cross_repo_contracts: list[dict[str, Any]] | dict[str, Any] | None = None,
        workspace_diffs: dict[str, dict[str, Any]] | None = None,
        expected_repo_branches: dict[str, str] | None = None,
        expected_changed_files: dict[str, list[str]] | None = None,
        logs: dict[str, Any] | None = None,
        artifacts: list[Artifact] | None = None,
    ) -> QAReport:
        """Independently verify a multi-repo delivery using explicit per-repository evidence."""
        checks_passed: list[str] = []
        checks_failed: list[str] = []
        missing_requirements: list[str] = []
        recommendations: list[str] = []
        checked_artifacts: list[str] = []
        hard_failure = False

        if result is not None and result.status != "succeeded":
            hard_failure = True
            checks_failed.append(f"execution_status:{result.status}")
            recommendations.append(
                f"Execution ended with status '{result.status}'; inspect error and retry."
            )

        normalized_repos = self._normalize_required_repos(
            required_repos=required_repos,
            expected_repo_branches=expected_repo_branches,
            expected_changed_files=expected_changed_files,
        )
        normalized_evidence, raw_artifact_extras = self._normalize_repo_evidence(
            repo_evidence=repo_evidence,
            workspace_diffs=workspace_diffs,
        )

        if not normalized_repos:
            missing_requirements.append("No required repositories declared.")

        seen_workspaces: dict[str, str] = {}
        repo_passed_test_exec: dict[str, bool] = {}
        repo_failed_flag: dict[str, bool] = {}
        repo_corpora: dict[str, str] = {}
        repo_changed_map: dict[str, list[str]] = {}
        repo_artifacts_map: dict[str, list[Artifact]] = {}

        for repo_id, repo_spec in normalized_repos.items():
            ev = normalized_evidence.get(repo_id)
            if ev is None:
                hard_failure = True
                repo_failed_flag[repo_id] = True
                repo_passed_test_exec[repo_id] = False
                checks_failed.append(f"missing_repo_evidence:{repo_id}")
                missing_requirements.append(
                    f"Missing evidence for required repository '{repo_id}'."
                )
                recommendations.append(
                    f"Collect independent workspace, git, test, and artifact evidence for '{repo_id}'."
                )
                continue

            repo_hard_fail = False

            # 1. Repo, workspace, branch, and commit SHA identity.
            if ev.repo_id.strip() != repo_id:
                repo_hard_fail = True
                checks_failed.append(
                    f"repo_id_mismatch:{repo_id}:actual={ev.repo_id}"
                )
            else:
                checks_passed.append(f"repo_id_matched:{repo_id}")

            ws_id = ev.workspace_id.strip()
            expected_ws = str(
                repo_spec.get("workspace_id")
                or repo_spec.get("expected_workspace_id")
                or ""
            ).strip()
            if not ws_id:
                repo_hard_fail = True
                checks_failed.append(f"missing_workspace_id:{repo_id}")
                missing_requirements.append(
                    f"Missing workspace_id for repository '{repo_id}'."
                )
            elif expected_ws and ws_id != expected_ws:
                repo_hard_fail = True
                checks_failed.append(
                    f"workspace_id_mismatch:{repo_id}:expected={expected_ws}:actual={ws_id}"
                )
            elif ws_id in seen_workspaces and seen_workspaces[ws_id] != repo_id:
                repo_hard_fail = True
                checks_failed.append(
                    f"duplicate_workspace_id:{repo_id}:{ws_id}:shared_with={seen_workspaces[ws_id]}"
                )
            else:
                seen_workspaces[ws_id] = repo_id
                checks_passed.append(f"repo_workspace_valid:{repo_id}:{ws_id}")

            actual_branch = ev.branch.strip()
            expected_branch = (
                ev.expected_branch.strip()
                or str(repo_spec.get("expected_branch") or "").strip()
            )
            if not actual_branch:
                repo_hard_fail = True
                checks_failed.append(f"missing_branch:{repo_id}")
                missing_requirements.append(
                    f"Missing branch metadata for repository '{repo_id}'."
                )
            elif expected_branch and actual_branch != expected_branch:
                repo_hard_fail = True
                checks_failed.append(
                    f"branch_mismatch:{repo_id}:expected={expected_branch}:actual={actual_branch}"
                )
                recommendations.append(
                    f"Ensure '{repo_id}' is on branch '{expected_branch}' (found '{actual_branch}')."
                )
            else:
                checks_passed.append(f"repo_branch_matched:{repo_id}:{actual_branch}")

            commit_sha = ev.commit_sha.strip()
            expected_commit = (
                ev.expected_commit_sha.strip()
                or str(repo_spec.get("expected_commit_sha") or "").strip()
            )
            if not self._is_strict_commit_sha(commit_sha):
                repo_hard_fail = True
                checks_failed.append(f"invalid_commit_sha:{repo_id}")
                recommendations.append(
                    f"Ensure '{repo_id}' has a valid 40-char non-zero commit_sha."
                )
            elif expected_commit and commit_sha.lower() != expected_commit.lower():
                repo_hard_fail = True
                checks_failed.append(
                    f"commit_sha_mismatch:{repo_id}:expected={expected_commit}:actual={commit_sha}"
                )
            else:
                checks_passed.append(f"repo_commit_sha_valid:{repo_id}")

            # 2. Non-empty diff / changed_files (unless explicitly waived).
            diff_waived = (
                ev.diff_waived
                or bool(repo_spec.get("diff_waived"))
                or ("empty_diff" in ev.waived_tests)
            )
            changed_files = self._extract_repo_changed_files(ev)
            repo_changed_map[repo_id] = changed_files
            diff_text = ev.diff.strip()

            if not changed_files and not diff_text:
                if diff_waived:
                    checks_passed.append(f"repo_diff_waived:{repo_id}")
                else:
                    repo_hard_fail = True
                    checks_failed.append(f"empty_diff:{repo_id}")
                    recommendations.append(
                        f"Diff for '{repo_id}' is empty; verify changes were produced or waive explicitly."
                    )
            elif not changed_files:
                if diff_waived:
                    checks_passed.append(f"repo_diff_waived:{repo_id}")
                else:
                    repo_hard_fail = True
                    checks_failed.append(f"empty_changed_files:{repo_id}")
                    recommendations.append(
                        f"Evidence for '{repo_id}' has no changed_files entries."
                    )
            else:
                checks_passed.append(
                    f"repo_changed_files_non_empty:{repo_id}:{len(changed_files)}"
                )
                exp_files = repo_spec.get("expected_changed_files") or []
                for exp_file in exp_files:
                    if any(
                        self._matches_expected_path(actual, exp_file)
                        for actual in changed_files
                    ):
                        checks_passed.append(
                            f"expected_changed_file:{repo_id}:{exp_file}"
                        )
                    else:
                        repo_hard_fail = True
                        checks_failed.append(
                            f"missing_expected_changed_file:{repo_id}:{exp_file}"
                        )
                        missing_requirements.append(
                            f"Expected changed file '{exp_file}' missing in '{repo_id}'."
                        )

            # 3. Independent per-repo test execution & log verification.
            repo_log_text = self._extract_repo_log_text(ev.logs)
            test_ok, test_present = self._verify_repo_tests(
                repo_id=repo_id,
                ev=ev,
                repo_spec=repo_spec,
                repo_log_text=repo_log_text,
                checks_passed=checks_passed,
                checks_failed=checks_failed,
                missing_requirements=missing_requirements,
                recommendations=recommendations,
            )
            if not test_ok:
                repo_hard_fail = True
            repo_passed_test_exec[repo_id] = test_present and test_ok

            # 4. Per-repo artifact integrity verification.
            repo_arts = list(ev.artifacts)
            repo_artifacts_map[repo_id] = repo_arts
            for idx, artifact in enumerate(repo_arts):
                checked_artifacts.append(f"{repo_id}:{artifact.path}")
                extra_meta = raw_artifact_extras.get((repo_id, idx))
                if self._verify_artifact_integrity(
                    artifact=artifact,
                    scope_prefix=f"{repo_id}:",
                    checks_passed=checks_passed,
                    checks_failed=checks_failed,
                    missing_requirements=missing_requirements,
                    recommendations=recommendations,
                    extra_meta=extra_meta,
                ):
                    repo_hard_fail = True

            expected_artifacts = repo_spec.get("expected_artifacts") or []
            for exp_art_path in expected_artifacts:
                matched_art = self._find_matching_artifact(repo_arts, exp_art_path)
                if matched_art is None:
                    repo_hard_fail = True
                    checks_failed.append(
                        f"missing_expected_artifact:{repo_id}:{exp_art_path}"
                    )
                    missing_requirements.append(
                        f"Expected artifact '{exp_art_path}' missing for '{repo_id}'."
                    )

            # 5. Per-repo acceptance criteria.
            repo_criteria = list(ev.acceptance_criteria)
            for spec_crit in repo_spec.get("acceptance_criteria") or []:
                if spec_crit not in repo_criteria:
                    repo_criteria.append(spec_crit)

            corpus = self._build_repo_corpus(
                ev=ev,
                repo_log_text=repo_log_text,
                changed_files=changed_files,
            )
            repo_corpora[repo_id] = corpus
            for criterion in repo_criteria:
                if self._criterion_supported(criterion, corpus):
                    checks_passed.append(f"repo_criterion_met:{repo_id}:{criterion}")
                else:
                    missing_requirements.append(
                        f"Unverified acceptance criterion for '{repo_id}': {criterion}"
                    )

            repo_failed_flag[repo_id] = repo_hard_fail
            if repo_hard_fail:
                hard_failure = True

        # 6. Cross-repo dependencies & contracts.
        if self._verify_cross_repo_contracts(
            normalized_repos=normalized_repos,
            repo_failed_flag=repo_failed_flag,
            repo_passed_test_exec=repo_passed_test_exec,
            repo_corpora=repo_corpora,
            repo_changed_map=repo_changed_map,
            cross_repo_contracts=cross_repo_contracts,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            missing_requirements=missing_requirements,
        ):
            hard_failure = True

        # Also validate any extra top-level artifacts if passed explicitly.
        if artifacts:
            for artifact in artifacts:
                checked_artifacts.append(artifact.path)
                if self._verify_artifact_integrity(
                    artifact=artifact,
                    scope_prefix="delivery:",
                    checks_passed=checks_passed,
                    checks_failed=checks_failed,
                    missing_requirements=missing_requirements,
                    recommendations=recommendations,
                ):
                    hard_failure = True

        # Fail closed: every declared repo must have independent passing test execution.
        all_repos_tested = bool(normalized_repos) and all(
            repo_passed_test_exec.get(rid, False) for rid in normalized_repos
        )

        if hard_failure or checks_failed:
            verdict: QAVerdict = "VERIFICATION_FAILED"
        elif not checks_passed or not all_repos_tested or missing_requirements:
            verdict = "INSUFFICIENT_EVIDENCE"
        elif result is not None and result.status != "succeeded":
            verdict = "VERIFICATION_FAILED"
        else:
            verdict = "VERIFIED_SUCCESS"

        if verdict == "INSUFFICIENT_EVIDENCE":
            recommendations.append(
                "Ensure every required repository has independent test_commands, exit_codes, and verified evidence."
            )

        resolved_task_id = (
            task_id
            or (subtask.task_id if subtask else "")
            or (result.task_id if result else "")
        )
        resolved_subtask_id = subtask.subtask_id if subtask else ""

        evidence_summary = (
            f"verdict={verdict}; repos={len(normalized_repos)}; "
            f"evidence_count={len(normalized_evidence)}; "
            f"passed={len(checks_passed)}; failed={len(checks_failed)}; "
            f"missing={len(missing_requirements)}"
        )

        return QAReport(
            task_id=resolved_task_id,
            subtask_id=resolved_subtask_id,
            verdict=verdict,
            checked_artifacts=checked_artifacts,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            missing_requirements=missing_requirements,
            evidence_summary=evidence_summary,
            recommendations=recommendations,
            created_at=datetime.now(timezone.utc),
        )

    @classmethod
    def _get_artifact_attr(
        cls,
        artifact: Artifact,
        name: str,
        extra_meta: dict[str, Any] | None = None,
    ) -> Any:
        val = getattr(artifact, name, None)
        if val is not None:
            return val
        model_extra = getattr(artifact, "model_extra", None)
        if isinstance(model_extra, dict) and name in model_extra:
            return model_extra[name]
        if extra_meta and name in extra_meta:
            return extra_meta[name]
        return None

    @classmethod
    def _is_artifact_integrity_proven(
        cls,
        artifact: Artifact,
        extra_meta: dict[str, Any] | None = None,
    ) -> bool:
        if not artifact.sha256 or not _SHA256_RE.match(artifact.sha256):
            return False
        integrity_status = cls._get_artifact_attr(artifact, "integrity_status", extra_meta)
        if integrity_status in {"mismatch", "missing"}:
            return False
        content = cls._get_artifact_attr(artifact, "content", extra_meta)
        if content is not None:
            raw = content if isinstance(content, bytes) else str(content).encode("utf-8")
            return hashlib.sha256(raw).hexdigest().lower() == artifact.sha256.lower()
        if integrity_status == "verified":
            verified_sha = cls._get_artifact_attr(artifact, "verified_sha256", extra_meta)
            if verified_sha is not None and _SHA256_RE.match(str(verified_sha)):
                return str(verified_sha).lower() == artifact.sha256.lower()
            return True
        return False

    @classmethod
    def _verify_artifact_integrity(
        cls,
        *,
        artifact: Artifact,
        scope_prefix: str,
        checks_passed: list[str],
        checks_failed: list[str],
        missing_requirements: list[str],
        recommendations: list[str],
        extra_meta: dict[str, Any] | None = None,
    ) -> bool:
        """Verify artifact non-emptiness and cryptographic provenance. Returns True on hard failure."""
        hard_failure = False
        label = f"{scope_prefix}{artifact.path}"

        if artifact.size_bytes <= 0:
            hard_failure = True
            checks_failed.append(f"empty_artifact:{label}")
            recommendations.append(
                f"Artifact '{label}' is empty (size_bytes=0)."
            )
        else:
            checks_passed.append(f"artifact_non_empty:{label}")

        integrity_status = cls._get_artifact_attr(artifact, "integrity_status", extra_meta)
        if integrity_status in {"mismatch", "missing"}:
            hard_failure = True
            checks_failed.append(f"artifact_integrity_{integrity_status}:{label}")
            recommendations.append(
                f"Artifact '{label}' failed backend integrity check ({integrity_status})."
            )
            return hard_failure

        if not artifact.sha256:
            missing_requirements.append(
                f"Missing sha256 checksum for artifact: {label}"
            )
            return hard_failure

        if not _SHA256_RE.match(artifact.sha256):
            hard_failure = True
            checks_failed.append(f"invalid_sha256:{label}")
            recommendations.append(
                f"Artifact '{label}' has malformed sha256 checksum."
            )
            return hard_failure

        content = cls._get_artifact_attr(artifact, "content", extra_meta)
        if content is not None:
            raw = content if isinstance(content, bytes) else str(content).encode("utf-8")
            computed = hashlib.sha256(raw).hexdigest()
            if computed.lower() != artifact.sha256.lower():
                hard_failure = True
                checks_failed.append(f"artifact_sha256_mismatch:{label}")
                recommendations.append(
                    f"Artifact '{label}' content SHA-256 ({computed}) does not match declared sha256 ({artifact.sha256})."
                )
            else:
                checks_passed.append(f"artifact_sha256_verified:{label}")
            return hard_failure

        if integrity_status == "verified":
            verified_sha = cls._get_artifact_attr(artifact, "verified_sha256", extra_meta)
            if verified_sha is not None and (
                not _SHA256_RE.match(str(verified_sha))
                or str(verified_sha).lower() != artifact.sha256.lower()
            ):
                hard_failure = True
                checks_failed.append(f"artifact_verified_sha256_mismatch:{label}")
                recommendations.append(
                    f"Artifact '{label}' verified_sha256 does not match declared sha256."
                )
            else:
                checks_passed.append(f"artifact_integrity_verified:{label}")
            return hard_failure

        # Never accept a bare hex string in Artifact.sha256 without trusted verification or content bytes.
        missing_requirements.append(
            f"Unverified artifact sha256 for '{label}': requires integrity_status='verified' or content bytes."
        )
        recommendations.append(
            f"Provide trusted backend verification (integrity_status='verified') or artifact content bytes for '{label}'."
        )
        return hard_failure

    @staticmethod
    def _normalize_required_repos(
        *,
        required_repos: list[str] | dict[str, dict[str, Any]] | None,
        expected_repo_branches: dict[str, str] | None,
        expected_changed_files: dict[str, list[str]] | None,
    ) -> dict[str, dict[str, Any]]:
        normalized: dict[str, dict[str, Any]] = {}
        if isinstance(required_repos, list):
            for repo_id in required_repos:
                rid = str(repo_id).strip()
                if rid:
                    normalized[rid] = {}
        elif isinstance(required_repos, dict):
            for repo_id, spec in required_repos.items():
                rid = str(repo_id).strip()
                if rid:
                    normalized[rid] = dict(spec) if isinstance(spec, dict) else {}

        if expected_repo_branches:
            for repo_id, branch in expected_repo_branches.items():
                rid = str(repo_id).strip()
                if rid:
                    entry = normalized.setdefault(rid, {})
                    entry.setdefault("expected_branch", branch)

        if expected_changed_files:
            for repo_id, files in expected_changed_files.items():
                rid = str(repo_id).strip()
                if rid:
                    entry = normalized.setdefault(rid, {})
                    entry.setdefault("expected_changed_files", list(files))

        return normalized

    @staticmethod
    def _normalize_repo_evidence(
        *,
        repo_evidence: dict[str, RepositoryEvidence | dict[str, Any]] | None,
        workspace_diffs: dict[str, dict[str, Any]] | None,
    ) -> tuple[dict[str, RepositoryEvidence], dict[tuple[str, int], dict[str, Any]]]:
        normalized: dict[str, RepositoryEvidence] = {}
        raw_artifact_extras: dict[tuple[str, int], dict[str, Any]] = {}

        if repo_evidence:
            for repo_id, item in repo_evidence.items():
                if isinstance(item, RepositoryEvidence):
                    normalized[repo_id] = item
                elif isinstance(item, dict):
                    raw_arts = item.get("artifacts")
                    if isinstance(raw_arts, list):
                        for idx, art in enumerate(raw_arts):
                            if isinstance(art, dict):
                                raw_artifact_extras[(repo_id, idx)] = dict(art)
                    payload = dict(item)
                    payload.setdefault("repo_id", repo_id)
                    normalized[repo_id] = RepositoryEvidence.model_validate(payload)
            return normalized, raw_artifact_extras

        if workspace_diffs:
            for repo_id, diff_data in workspace_diffs.items():
                if not isinstance(diff_data, dict):
                    continue
                payload = {
                    "repo_id": str(diff_data.get("repo_id") or repo_id),
                    "workspace_id": str(diff_data.get("workspace_id") or ""),
                    "branch": str(
                        diff_data.get("branch") or diff_data.get("working_branch") or ""
                    ),
                    "commit_sha": str(
                        diff_data.get("commit_sha") or diff_data.get("head_commit") or ""
                    ),
                    "base_commit_sha": str(diff_data.get("base_commit_sha") or ""),
                    "changed_files": diff_data.get("changed_files") or [],
                    "diff": str(diff_data.get("diff") or ""),
                    "test_commands": diff_data.get("test_commands") or [],
                    "exit_codes": diff_data.get("exit_codes") or [],
                    "logs": diff_data.get("logs") or "",
                    "artifacts": diff_data.get("artifacts") or [],
                    "acceptance_criteria": diff_data.get("acceptance_criteria") or [],
                    "expected_branch": str(diff_data.get("expected_branch") or ""),
                    "expected_commit_sha": str(diff_data.get("expected_commit_sha") or ""),
                    "waived_tests": diff_data.get("waived_tests") or [],
                    "diff_waived": bool(diff_data.get("diff_waived", False)),
                }
                raw_arts = payload.get("artifacts")
                if isinstance(raw_arts, list):
                    for idx, art in enumerate(raw_arts):
                        if isinstance(art, dict):
                            raw_artifact_extras[(repo_id, idx)] = dict(art)
                normalized[repo_id] = RepositoryEvidence.model_validate(payload)

        return normalized, raw_artifact_extras

    def _verify_repo_tests(
        self,
        *,
        repo_id: str,
        ev: RepositoryEvidence,
        repo_spec: dict[str, Any],
        repo_log_text: str,
        checks_passed: list[str],
        checks_failed: list[str],
        missing_requirements: list[str],
        recommendations: list[str],
    ) -> tuple[bool, bool]:
        """Verify independent test execution in a single repo. Returns (ok, has_test_evidence)."""
        ok = True
        has_test_evidence = False
        waived = {w.strip().lower() for w in ev.waived_tests if w.strip()}

        if not ev.test_commands or not ev.exit_codes:
            missing_requirements.append(
                f"Missing independent test execution evidence (test_commands/exit_codes) for '{repo_id}'."
            )
            recommendations.append(
                f"Run tests in '{repo_id}' and record both test_commands and exit_codes."
            )
        else:
            has_test_evidence = True
            if isinstance(ev.exit_codes, list):
                if len(ev.exit_codes) != len(ev.test_commands):
                    ok = False
                    checks_failed.append(
                        f"test_exit_code_count_mismatch:{repo_id}:cmds={len(ev.test_commands)}:codes={len(ev.exit_codes)}"
                    )
                else:
                    for cmd, code in zip(ev.test_commands, ev.exit_codes):
                        if code == 0:
                            checks_passed.append(f"repo_test_passed:{repo_id}:{cmd}")
                        else:
                            ok = False
                            checks_failed.append(
                                f"repo_test_failed:{repo_id}:{cmd}:exit={code}"
                            )
                            recommendations.append(
                                f"Test command '{cmd}' in '{repo_id}' exited with {code}."
                            )
            elif isinstance(ev.exit_codes, dict):
                for cmd in ev.test_commands:
                    if cmd not in ev.exit_codes:
                        ok = False
                        checks_failed.append(f"missing_test_exit_code:{repo_id}:{cmd}")
                    elif ev.exit_codes[cmd] != 0:
                        ok = False
                        checks_failed.append(
                            f"repo_test_failed:{repo_id}:{cmd}:exit={ev.exit_codes[cmd]}"
                        )
                    else:
                        checks_passed.append(f"repo_test_passed:{repo_id}:{cmd}")
                for cmd, code in ev.exit_codes.items():
                    if cmd not in ev.test_commands and code != 0:
                        ok = False
                        checks_failed.append(
                            f"repo_test_failed:{repo_id}:{cmd}:exit={code}"
                        )

        required_tests = repo_spec.get("required_tests") or []
        for req_test in required_tests:
            req_str = str(req_test).strip()
            if not req_str:
                continue
            ran = any(req_str in cmd for cmd in ev.test_commands)
            is_waived = req_str.lower() in waived
            if ran:
                checks_passed.append(f"required_test_ran:{repo_id}:{req_str}")
            elif is_waived:
                checks_passed.append(f"required_test_waived:{repo_id}:{req_str}")
            else:
                ok = False
                checks_failed.append(f"missing_required_test:{repo_id}:{req_str}")
                missing_requirements.append(
                    f"Required test '{req_str}' was not executed in '{repo_id}'."
                )

        if repo_log_text:
            lowered = repo_log_text.lower()
            failed_match = _FAILED_COUNT_RE.search(repo_log_text)
            if failed_match:
                ok = False
                checks_failed.append(
                    f"repo_tests_failed:{repo_id}:{failed_match.group(1)}"
                )
            elif any(marker in lowered for marker in _LOG_FAILURE_MARKERS):
                ok = False
                checks_failed.append(f"repo_log_error:{repo_id}")

            skipped_match = _SKIPPED_COUNT_RE.search(repo_log_text)
            if skipped_match and not waived:
                ok = False
                checks_failed.append(
                    f"repo_tests_skipped_without_waiver:{repo_id}:{skipped_match.group(1)}"
                )
            if _NO_TESTS_RE.search(repo_log_text) and not waived:
                ok = False
                checks_failed.append(f"repo_no_tests_executed:{repo_id}")

        return ok, has_test_evidence

    @staticmethod
    def _verify_cross_repo_contracts(
        *,
        normalized_repos: dict[str, dict[str, Any]],
        repo_failed_flag: dict[str, bool],
        repo_passed_test_exec: dict[str, bool],
        repo_corpora: dict[str, str],
        repo_changed_map: dict[str, list[str]],
        cross_repo_contracts: list[dict[str, Any]] | dict[str, Any] | None,
        checks_passed: list[str],
        checks_failed: list[str],
        missing_requirements: list[str],
    ) -> bool:
        hard_failure = False

        for repo_id, spec in normalized_repos.items():
            deps = spec.get("depends_on") or []
            for dep in deps:
                dep_id = str(dep).strip()
                if not dep_id:
                    continue
                if dep_id not in normalized_repos or repo_failed_flag.get(dep_id, True):
                    hard_failure = True
                    checks_failed.append(
                        f"cross_repo_dependency_failed:{repo_id}->{dep_id}"
                    )
                elif not repo_passed_test_exec.get(dep_id, False):
                    missing_requirements.append(
                        f"Cross-repo dependency '{dep_id}' for '{repo_id}' lacks passing test evidence."
                    )
                else:
                    checks_passed.append(
                        f"cross_repo_dependency_ok:{repo_id}->{dep_id}"
                    )

        if isinstance(cross_repo_contracts, list):
            for idx, contract in enumerate(cross_repo_contracts):
                if not isinstance(contract, dict):
                    continue
                src = str(contract.get("source_repo") or "").strip()
                tgt = str(contract.get("target_repo") or "").strip()
                name = str(contract.get("name") or f"contract-{idx}").strip()
                if src and (src not in normalized_repos or repo_failed_flag.get(src, True)):
                    hard_failure = True
                    checks_failed.append(f"cross_repo_contract_source_failed:{name}:{src}")
                    continue
                if tgt and (tgt not in normalized_repos or repo_failed_flag.get(tgt, True)):
                    hard_failure = True
                    checks_failed.append(f"cross_repo_contract_target_failed:{name}:{tgt}")
                    continue
                req_files = contract.get("required_files") or {}
                if isinstance(req_files, dict):
                    for r_id, paths in req_files.items():
                        changed = repo_changed_map.get(r_id, [])
                        for p in paths or []:
                            if not any(
                                IndependentQAAgent._matches_expected_path(a, p)
                                for a in changed
                            ):
                                hard_failure = True
                                checks_failed.append(
                                    f"cross_repo_contract_missing_file:{name}:{r_id}:{p}"
                                )
                req_tokens = contract.get("required_tokens") or []
                for tok in req_tokens:
                    tok_l = str(tok).lower()
                    if src and tok_l not in repo_corpora.get(src, ""):
                        missing_requirements.append(
                            f"Cross-repo contract '{name}' token '{tok}' not evidenced in '{src}'."
                        )
                    if tgt and tok_l not in repo_corpora.get(tgt, ""):
                        missing_requirements.append(
                            f"Cross-repo contract '{name}' token '{tok}' not evidenced in '{tgt}'."
                        )
                if not hard_failure:
                    checks_passed.append(f"cross_repo_contract_ok:{name}")

        return hard_failure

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
    def _extract_repo_log_text(logs: str | dict[str, Any]) -> str:
        if isinstance(logs, str):
            return logs.strip()
        if isinstance(logs, dict):
            chunks: list[str] = []
            for val in logs.values():
                if isinstance(val, str) and val.strip():
                    chunks.append(val.strip())
            return "\n".join(chunks)
        return ""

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
    def _build_repo_corpus(
        *,
        ev: RepositoryEvidence,
        repo_log_text: str,
        changed_files: list[str],
    ) -> str:
        parts = [repo_log_text, ev.diff, *changed_files, *ev.test_commands]
        for artifact in ev.artifacts:
            parts.append(artifact.path)
            if artifact.preview:
                parts.append(artifact.preview)
        if isinstance(ev.logs, dict) and "acceptance_criteria" in ev.logs:
            parts.append(str(ev.logs["acceptance_criteria"]))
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

    @staticmethod
    def _is_valid_commit_sha(commit_sha: str) -> bool:
        if not commit_sha or not _COMMIT_SHA_RE.match(commit_sha):
            return False
        return set(commit_sha.lower()) != {"0"}

    @staticmethod
    def _is_strict_commit_sha(commit_sha: str) -> bool:
        if not commit_sha or not _FULL_COMMIT_SHA_RE.match(commit_sha):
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
    def _extract_repo_changed_files(ev: RepositoryEvidence) -> list[str]:
        files = [f.strip() for f in ev.changed_files if f and f.strip()]
        if not files and ev.diff:
            for match in _DIFF_FILE_RE.finditer(ev.diff):
                b_path = match.group(2).strip()
                if b_path and b_path != "/dev/null":
                    files.append(b_path)
        return files

    @staticmethod
    def _matches_expected_path(actual_path: str, expected_path: str) -> bool:
        norm_actual = actual_path.strip().lstrip("./")
        norm_expected = expected_path.strip().lstrip("./")
        return norm_actual == norm_expected or norm_actual.endswith("/" + norm_expected)
