"""Phase 3.2 tests for MultiRepoCoordinator, multi-repo DAG execution, and adversarial QA verification."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_runtime.agents.schemas import ExecutionPlan, PlanTask
from agent_runtime.execution.schemas import (
    Artifact,
    CommandResult,
    ExecutionResult,
    SubtaskNode,
)
from agent_runtime.orchestration.executor import ExecutionOrchestrator
from agent_runtime.orchestration.multi_repo import (
    MultiRepoCoordinator,
    RepositoryNotApprovedError,
)
from agent_runtime.orchestration.store import ExecutionStore
from agent_runtime.qa.verifier import IndependentQAAgent, RepositoryEvidence

SHA_A = "a" * 40
SHA_B = "b" * 40
VALID_ARTIFACT_SHA256 = "c" * 64
VALID_CONTENT_BYTES = b"verified-artifact-payload"
VALID_CONTENT_SHA256 = hashlib.sha256(VALID_CONTENT_BYTES).hexdigest()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_passing_repo_evidence(
    repo_id: str,
    *,
    workspace_id: str | None = None,
    branch: str = "feat/phase32",
    commit_sha: str | None = None,
    changed_files: list[str] | None = None,
    diff: str | None = None,
    test_commands: list[str] | None = None,
    exit_codes: list[int] | dict[str, int] | None = None,
    logs: str | dict[str, Any] = "3 tests passed\nall tests passed",
    artifacts: list[Artifact] | None = None,
    expected_branch: str = "",
) -> RepositoryEvidence:
    ws_id = workspace_id if workspace_id is not None else f"ws-{repo_id}"
    sha = commit_sha if commit_sha is not None else (SHA_A if repo_id == "repo-a" else SHA_B)
    files = changed_files if changed_files is not None else [f"{repo_id}/service.py"]
    patch = (
        diff
        if diff is not None
        else f"diff --git a/{files[0]} b/{files[0]}\n+def ok(): return True\n"
        if files
        else ""
    )
    art_list = (
        artifacts
        if artifacts is not None
        else [
            Artifact(
                artifact_id=f"art-{repo_id}",
                session_id=f"sess-{repo_id}",
                task_id="task-p32",
                path=f"{repo_id}/report.json",
                sha256=VALID_ARTIFACT_SHA256,
                verified_sha256=VALID_ARTIFACT_SHA256,
                size_bytes=128,
                integrity_status="verified",
                verification_source="backend",
                preview="3 tests passed",
            )
        ]
    )
    return RepositoryEvidence(
        repo_id=repo_id,
        workspace_id=ws_id,
        branch=branch,
        commit_sha=sha,
        changed_files=files,
        diff=patch,
        test_commands=test_commands if test_commands is not None else [f"pytest {repo_id}"],
        exit_codes=exit_codes if exit_codes is not None else [0],
        logs=logs,
        artifacts=art_list,
        expected_branch=expected_branch,
    )


def _make_multirepo_plan() -> ExecutionPlan:
    return ExecutionPlan(
        objective="Implement cross-repo API and client feature",
        summary="Update repo-a API, prepare repo-b config in parallel, then integrate in repo-b.",
        assumptions=[],
        tasks=[
            PlanTask(
                id="T1",
                title="Update repo-a API contract",
                description="Add endpoint in repo-a",
                dependencies=[],
                required_tools=["write_file", "run_command"],
                acceptance_criteria=["repo-a tests passed"],
            ),
            PlanTask(
                id="T2",
                title="Prepare repo-b scaffolding",
                description="Prepare independent module in repo-b",
                dependencies=[],
                required_tools=["write_file", "run_command"],
                acceptance_criteria=["repo-b scaffolding tests passed"],
            ),
            PlanTask(
                id="T3",
                title="Integrate repo-a contract in repo-b",
                description="Wire client in repo-b against repo-a contract",
                dependencies=["T1", "T2"],
                required_tools=["write_file", "run_command"],
                acceptance_criteria=["repo-b integration tests passed"],
            ),
        ],
        dependencies=[],
        required_tools=["write_file", "run_command"],
        risks=[],
        acceptance_criteria=["All repo tests passed"],
    )


# ---------------------------------------------------------------------------
# 1. Mission D: Multi-repo execution integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_repo_coordinator_rejects_llm_invented_repo_ids() -> None:
    coordinator = MultiRepoCoordinator()
    backend_client = SimpleNamespace(
        list_repositories=AsyncMock(
            return_value={
                "repositories": [
                    {"repo_id": "repo-a", "name": "Service A", "active": True},
                    {"repo_id": "repo-b", "name": "Service B", "active": True},
                    {"repo_id": "repo-disabled", "name": "Disabled", "active": False},
                ]
            }
        )
    )

    approved = await coordinator.validate_repositories(
        ["repo-a", "repo-b"], backend_client
    )
    assert [r["repo_id"] for r in approved] == ["repo-a", "repo-b"]

    with pytest.raises(RepositoryNotApprovedError) as exc_info:
        await coordinator.validate_repositories(
            ["repo-a", "hallucinated-repo-xyz", "repo-disabled"],
            backend_client,
        )

    assert exc_info.value.unapproved_repo_ids == [
        "hallucinated-repo-xyz",
        "repo-disabled",
    ]


@pytest.mark.asyncio
async def test_multi_repo_coordinator_concurrent_allocation_and_partial_failure_cleanup() -> None:
    coordinator = MultiRepoCoordinator()

    in_flight = 0
    max_in_flight = 0
    both_entered = asyncio.Event()

    async def _concurrent_allocate(**kwargs: Any) -> dict[str, Any]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if in_flight >= 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {
            "workspace_id": f"ws-{kwargs['repo_id']}",
            "task_id": kwargs["task_id"],
            "repo_id": kwargs["repo_id"],
            "branch": kwargs["working_branch"],
            "idempotency_key": kwargs["idempotency_key"],
        }

    ok_backend = SimpleNamespace(
        allocate_workspace=AsyncMock(side_effect=_concurrent_allocate),
        cleanup_workspace=AsyncMock(),
    )

    allocations = await coordinator.allocate_task_workspaces(
        "task-concurrent",
        {"repo-a": "feat/p32", "repo-b": "feat/p32"},
        ok_backend,
        max_concurrent=4,
    )
    assert max_in_flight == 2
    assert allocations["repo-a"]["workspace_id"] == "ws-repo-a"
    assert allocations["repo-b"]["workspace_id"] == "ws-repo-b"
    assert allocations["repo-a"]["idempotency_key"] == "ws-task-concurrent-repo-a"
    assert allocations["repo-b"]["idempotency_key"] == "ws-task-concurrent-repo-b"

    # Partial failure: repo-a allocates, repo-b fails -> repo-a workspace must be cleaned up.
    async def _partial_fail_allocate(**kwargs: Any) -> dict[str, Any]:
        if kwargs["repo_id"] == "repo-b":
            raise RuntimeError("disk quota exceeded for repo-b")
        return {
            "workspace_id": "ws-repo-a-partial",
            "task_id": kwargs["task_id"],
            "repo_id": kwargs["repo_id"],
            "branch": kwargs["working_branch"],
        }

    failing_backend = SimpleNamespace(
        allocate_workspace=AsyncMock(side_effect=_partial_fail_allocate),
        cleanup_workspace=AsyncMock(),
    )

    with pytest.raises(RuntimeError, match="rolled back 1 partial allocation"):
        await coordinator.allocate_task_workspaces(
            "task-partial-fail",
            {"repo-a": "feat/p32", "repo-b": "feat/p32"},
            failing_backend,
        )

    failing_backend.cleanup_workspace.assert_awaited_once_with("ws-repo-a-partial")


@pytest.mark.asyncio
async def test_execution_orchestrator_2repo_dag_with_separate_workspaces_and_qa(
    make_settings: Any,
    tmp_path: Path,
) -> None:
    settings = make_settings(max_concurrent_executions=4)
    plan = _make_multirepo_plan()
    task_id = "task-mr-dag-1"

    execution_order: list[str] = []
    subtask_workspaces: dict[str, tuple[str | None, str | None]] = {}
    session_records: dict[str, dict[str, Any]] = {}
    session_counter = {"n": 0}

    async def _allocate_workspace(**kwargs: Any) -> dict[str, Any]:
        rid = kwargs["repo_id"]
        return {
            "workspace_id": f"ws-{rid}",
            "task_id": kwargs["task_id"],
            "repo_id": rid,
            "branch": kwargs["working_branch"],
            "base_commit": "1" * 40,
            "idempotency_key": kwargs["idempotency_key"],
        }

    async def _get_workspace_diff(workspace_id: str) -> dict[str, Any]:
        rid = workspace_id.replace("ws-", "", 1)
        return {
            "workspace_id": workspace_id,
            "repo_id": rid,
            "branch": "feat/phase32",
            "head_commit": SHA_A if rid == "repo-a" else SHA_B,
            "changed_files": [f"{rid}/module.py"],
            "diff": f"diff --git a/{rid}/module.py b/{rid}/module.py\n+updated\n",
        }

    async def _create_execution(exec_task: Any) -> dict[str, Any]:
        session_counter["n"] += 1
        sid = f"sess-{session_counter['n']}"
        execution_order.append(exec_task.subtask_id)
        subtask_workspaces[exec_task.subtask_id] = (
            exec_task.repo_id,
            exec_task.workspace_id,
        )
        rid = exec_task.repo_id or "repo-a"
        criteria_text = (
            "repo-a tests passed"
            if exec_task.subtask_id == "T1"
            else "repo-b scaffolding tests passed"
            if exec_task.subtask_id == "T2"
            else "repo-b integration tests passed"
        )
        session_records[sid] = {
            "status": "succeeded",
            "exit_code": 0,
            "stdout_tail": f"{criteria_text}; 2 tests passed",
            "logs": {"stdout": f"{criteria_text}\n2 tests passed\nall tests passed"},
            "artifacts": [
                Artifact(
                    artifact_id=f"art-{sid}",
                    session_id=sid,
                    task_id=exec_task.task_id,
                    path=f"{rid}/{exec_task.subtask_id}.log",
                    sha256=VALID_ARTIFACT_SHA256,
                    verified_sha256=VALID_ARTIFACT_SHA256,
                    size_bytes=64,
                    integrity_status="verified",
                    verification_source="backend",
                    preview=criteria_text,
                ).model_dump()
            ],
            "command_results": [
                {
                    "command": f"pytest {rid}/{exec_task.subtask_id}",
                    "exit_code": 0,
                    "stdout_tail": "2 passed",
                    "stderr_tail": "",
                    "duration_sec": 0.1,
                }
            ],
        }
        return {"session_id": sid, "status": "running"}

    async def _get_execution(session_id: str) -> dict[str, Any]:
        rec = session_records[session_id]
        return {
            "session_id": session_id,
            "status": rec["status"],
            "exit_code": rec["exit_code"],
            "stdout_tail": rec["stdout_tail"],
            "stderr_tail": "",
            "command_results": rec["command_results"],
            "artifacts": rec["artifacts"],
            "duration_sec": 0.1,
        }

    backend = MagicMock()
    backend.list_repositories = AsyncMock(
        return_value=[
            {"repo_id": "repo-a", "name": "Repo A", "active": True},
            {"repo_id": "repo-b", "name": "Repo B", "active": True},
        ]
    )
    backend.allocate_workspace = AsyncMock(side_effect=_allocate_workspace)
    backend.get_workspace_diff = AsyncMock(side_effect=_get_workspace_diff)
    backend.list_sandboxes = AsyncMock(
        return_value=[
            {
                "profile_id": "sbx-1",
                "provider": "docker",
                "os": "linux",
                "cpu_cores": 4.0,
                "ram_mb": 4096,
                "disk_mb": 8192,
                "network_policy": "restricted",
                "health_status": "healthy",
            }
        ]
    )
    backend.create_execution = AsyncMock(side_effect=_create_execution)
    backend.get_execution = AsyncMock(side_effect=_get_execution)
    backend.get_execution_events = AsyncMock(return_value=[])
    backend.get_execution_logs = AsyncMock(
        side_effect=lambda sid: session_records[sid]["logs"]
    )
    backend.get_execution_artifacts = AsyncMock(
        side_effect=lambda sid: session_records[sid]["artifacts"]
    )
    backend.transition_task = AsyncMock(return_value={})
    backend.fail_task = AsyncMock(return_value={})
    backend.record_event = AsyncMock(return_value={})

    qa_agent = IndependentQAAgent()
    orig_verify = qa_agent.verify_multi_repo_delivery
    qa_calls: list[dict[str, Any]] = []

    def _verify_spy(*args: Any, **kwargs: Any) -> Any:
        qa_calls.append(kwargs)
        return orig_verify(*args, **kwargs)

    # Preserve original signature for inspect.signature() in ExecutionOrchestrator.
    import functools

    functools.update_wrapper(_verify_spy, orig_verify)
    qa_agent.verify_multi_repo_delivery = _verify_spy  # type: ignore[method-assign]

    with ExecutionStore(tmp_path / "p32_orch.db") as store:
        store.init_db()
        store.create_or_get_run(
            task_id=task_id,
            plan=plan,
            status="running",
            owner_user_id="user-1",
        )
        store.upsert_subtasks(
            task_id,
            [
                SubtaskNode(
                    subtask_id="T1",
                    task_id=task_id,
                    title="Update repo-a API contract",
                    dependencies=[],
                    required_tools=["write_file", "run_command"],
                    acceptance_criteria=["repo-a tests passed"],
                    repo_id="repo-a",
                ),
                SubtaskNode(
                    subtask_id="T2",
                    task_id=task_id,
                    title="Prepare repo-b scaffolding",
                    dependencies=[],
                    required_tools=["write_file", "run_command"],
                    acceptance_criteria=["repo-b scaffolding tests passed"],
                    repo_id="repo-b",
                ),
                SubtaskNode(
                    subtask_id="T3",
                    task_id=task_id,
                    title="Integrate repo-a contract in repo-b",
                    dependencies=["T1", "T2"],
                    required_tools=["write_file", "run_command"],
                    acceptance_criteria=["repo-b integration tests passed"],
                    repo_id="repo-b",
                ),
            ],
        )

        orchestrator = ExecutionOrchestrator(
            settings=settings,
            backend_client=backend,
            store=store,
            qa_agent=qa_agent,
        )
        result = await orchestrator.start_execution(
            task_id=task_id,
            owner_user_id="user-1",
            plan=plan,
            poll_interval_sec=0.01,
            repo_branches={"repo-a": "feat/phase32", "repo-b": "feat/phase32"},
        )

    assert result["status"] == "completed", (
        f"subtasks={[(s['subtask_id'], s['status'], s['error']) for s in result['subtasks']]} "
        f"qa={result.get('multi_repo_qa_report')}"
    )
    assert result["multi_repo_qa_report"]["verdict"] == "VERIFIED_SUCCESS"
    assert len(qa_calls) == 1

    # Separate workspace_id per repository
    assert subtask_workspaces["T1"] == ("repo-a", "ws-repo-a")
    assert subtask_workspaces["T2"] == ("repo-b", "ws-repo-b")
    assert subtask_workspaces["T3"] == ("repo-b", "ws-repo-b")

    # Cross-repo dependency respected: T1 and T2 both ran before T3
    assert set(execution_order[:2]) == {"T1", "T2"}
    assert execution_order[2] == "T3"


# ---------------------------------------------------------------------------
# 2. Mission E: Per-repository QA & adversarial tests
# ---------------------------------------------------------------------------


def test_qa_both_repos_pass_verified_success() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence("repo-b"),
        },
        expected_repo_branches={"repo-a": "feat/phase32", "repo-b": "feat/phase32"},
        task_id="task-e1",
    )
    assert report.verdict == "VERIFIED_SUCCESS"
    assert not report.checks_failed
    assert not report.missing_requirements


def test_qa_repo_a_passes_repo_b_has_no_tests_rejected() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b",
                test_commands=[],
                exit_codes=[],
                logs="files updated",
            ),
        },
        task_id="task-e2",
    )
    assert report.verdict in {"VERIFICATION_FAILED", "INSUFFICIENT_EVIDENCE"}
    assert any("repo-b" in msg for msg in report.missing_requirements)


def test_qa_repo_a_passes_repo_b_tests_fail_rejected() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b",
                exit_codes=[1],
                logs="1 failed, 2 passed",
            ),
        },
        task_id="task-e3",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert any("repo_test_failed:repo-b" in c for c in report.checks_failed)


@pytest.mark.parametrize(
    "bad_sha",
    ["0000000", "0" * 40, "not-a-sha", "a1b2c3d"],
)
def test_qa_repo_b_fabricated_or_invalid_commit_sha_rejected(bad_sha: str) -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence("repo-b", commit_sha=bad_sha),
        },
        task_id="task-e4",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert "invalid_commit_sha:repo-b" in report.checks_failed


def test_qa_repo_b_branch_mismatch_rejected() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence("repo-b", branch="feat/wrong-branch"),
        },
        expected_repo_branches={"repo-a": "feat/phase32", "repo-b": "feat/phase32"},
        task_id="task-e5",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert any(c.startswith("branch_mismatch:repo-b:") for c in report.checks_failed)


def test_qa_one_repo_empty_diff_rejected() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b", changed_files=[], diff=""
            ),
        },
        task_id="task-e6",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert "empty_diff:repo-b" in report.checks_failed


def test_qa_artifact_unknown_integrity_without_content_rejected() -> None:
    qa = IndependentQAAgent()
    unverified_artifact = Artifact(
        artifact_id="art-unverified",
        session_id="sess-repo-b",
        task_id="task-e7a",
        path="repo-b/report.json",
        sha256=VALID_ARTIFACT_SHA256,
        size_bytes=64,
        integrity_status="unknown",
    )
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b", artifacts=[unverified_artifact]
            ),
        },
        task_id="task-e7a",
    )
    assert report.verdict in {"VERIFICATION_FAILED", "INSUFFICIENT_EVIDENCE"}
    assert any("integrity_status='verified'" in req for req in report.missing_requirements)


def test_qa_artifact_integrity_mismatch_rejected() -> None:
    qa = IndependentQAAgent()
    mismatch_artifact = Artifact(
        artifact_id="art-mismatch",
        session_id="sess-repo-b",
        task_id="task-e7b",
        path="repo-b/report.json",
        sha256=VALID_ARTIFACT_SHA256,
        size_bytes=64,
        integrity_status="mismatch",
    )
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b", artifacts=[mismatch_artifact]
            ),
        },
        task_id="task-e7b",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert "artifact_integrity_mismatch:repo-b:repo-b/report.json" in report.checks_failed


def test_qa_artifact_content_bytes_hash_mismatch_rejected() -> None:
    qa = IndependentQAAgent()
    repo_b_dict = _make_passing_repo_evidence("repo-b").model_dump()
    repo_b_dict["artifacts"] = [
        {
            "artifact_id": "art-tampered",
            "session_id": "sess-repo-b",
            "task_id": "task-e7c",
            "path": "repo-b/report.json",
            "sha256": VALID_CONTENT_SHA256,
            "size_bytes": 64,
            "integrity_status": "unknown",
            "content": b"tampered-bytes-not-matching-sha256",
        }
    ]
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": repo_b_dict,
        },
        task_id="task-e7c",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert "artifact_sha256_mismatch:repo-b:repo-b/report.json" in report.checks_failed


def test_qa_one_repo_omitted_from_evidence_rejected() -> None:
    qa = IndependentQAAgent()
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
        },
        task_id="task-e8",
    )
    assert report.verdict == "VERIFICATION_FAILED"
    assert "missing_repo_evidence:repo-b" in report.checks_failed


def test_qa_shared_exit_code_zero_but_one_repo_missing_tests_rejected() -> None:
    qa = IndependentQAAgent()
    shared_ok_result = ExecutionResult(
        session_id="sess-shared",
        task_id="task-e9",
        status="succeeded",
        exit_code=0,
        command_results=[
            CommandResult(command="pytest", exit_code=0, stdout_tail="5 passed")
        ],
    )
    report = qa.verify_multi_repo_delivery(
        required_repos=["repo-a", "repo-b"],
        repo_evidence={
            "repo-a": _make_passing_repo_evidence("repo-a"),
            "repo-b": _make_passing_repo_evidence(
                "repo-b",
                test_commands=[],
                exit_codes=[],
                logs="repo-b built without running tests",
            ),
        },
        result=shared_ok_result,
        task_id="task-e9",
    )
    assert report.verdict in {"VERIFICATION_FAILED", "INSUFFICIENT_EVIDENCE"}
    assert any("repo-b" in msg for msg in report.missing_requirements)
