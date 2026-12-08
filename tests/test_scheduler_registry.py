"""Invariant tests for the declarative Scheduler JOB_REGISTRY and jobs/ package."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from nobrainr.scheduler import (
    JOB_REGISTRY,
    JOB_SPECS_BY_NAME,
    LLM_JOB_DELAYS,
    LLM_JOB_TIMEOUT_OVERRIDES,
    SQL_JOB_DELAYS,
    Scheduler,
)


def test_job_registry_names_are_unique_and_resolvable():
    names = [spec.name for spec in JOB_REGISTRY]
    assert len(names) == len(set(names)), "Duplicate job name in JOB_REGISTRY"
    assert len(JOB_SPECS_BY_NAME) == len(JOB_REGISTRY)

    for spec in JOB_REGISTRY:
        assert spec.kind in ("sql", "system", "llm", "external")
        assert spec.configured_interval_hours() > 0
        assert spec.initial_delay >= 0
        if spec.timeout_s is not None:
            assert spec.timeout_s > 0
        runner = spec.resolve_runner(Scheduler)
        assert inspect.iscoroutinefunction(runner), f"{spec.name} runner is not async"


def test_get_jobs_matches_registry_one_to_one():
    sched = Scheduler()
    reported = sched.get_jobs()
    assert [j["name"] for j in reported] == [spec.name for spec in JOB_REGISTRY]
    for item, spec in zip(reported, JOB_REGISTRY, strict=True):
        assert item["type"] == spec.kind
        assert item["interval_hours"] == spec.configured_interval_hours()


def test_derived_lookup_tables_match_registry():
    for spec in JOB_REGISTRY:
        if spec.kind in ("sql", "system"):
            assert SQL_JOB_DELAYS[spec.name] == spec.initial_delay
        elif spec.kind == "llm":
            assert LLM_JOB_DELAYS[spec.name] == spec.initial_delay
            if spec.timeout_s is not None:
                assert LLM_JOB_TIMEOUT_OVERRIDES[spec.name] == spec.timeout_s
            else:
                assert spec.name not in LLM_JOB_TIMEOUT_OVERRIDES


def test_jobs_package_never_imports_mcp_server():
    jobs_dir = Path(__file__).resolve().parents[1] / "src" / "nobrainr" / "jobs"
    for py_file in sorted(jobs_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("nobrainr.mcp"), (
                    f"{py_file.name} imports upward from {node.module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("nobrainr.mcp"), (
                        f"{py_file.name} imports upward from {alias.name}"
                    )
