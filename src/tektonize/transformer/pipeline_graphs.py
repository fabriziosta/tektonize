"""Build PipelineFragment graphs from supported stage/control operations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tektonize.tekton.pipeline_fragment import (
    PipelineFragment,
    TaskRef,
    WhenCondition,
)
from tektonize.transformer.name_converter import camel_to_snake


@dataclass
class StageOp:
    name: str
    body_task: str = ""
    ops: list[Any] = field(default_factory=list)


@dataclass
class ParallelOp:
    branches: list[tuple[str, list[Any]]] = field(default_factory=list)


@dataclass
class RetryOp:
    attempts: int
    body: list[Any] = field(default_factory=list)


@dataclass
class TimeoutOp:
    duration: str
    body: list[Any] = field(default_factory=list)


@dataclass
class CleanupOp:
    body: list[Any] = field(default_factory=list)
    scope: str = "local"  # local | pipeline


_TIMEOUT_UNITS = {
    "NANOSECONDS": "ns",
    "MICROSECONDS": "us",
    "MILLISECONDS": "ms",
    "SECONDS": "s",
    "MINUTES": "m",
    "HOURS": "h",
    "DAYS": "h",  # Tekton has no ``d``; normalize days → hours (*24 at parse).
}


def jenkins_retry_to_tekton(attempts: int) -> int:
    """Jenkins ``retry(N)`` allows N total attempts → Tekton ``retries=N-1``."""
    if attempts <= 0:
        return 0
    return max(0, attempts - 1)


def normalize_timeout_duration(time_value: str, unit: str) -> str:
    """Convert Jenkins timeout time/unit to Tekton duration (no ``d`` suffix)."""
    from tektonize.parser.operation_syntax import UnsupportedSyntax

    unit_u = unit.upper()
    if not time_value.isdigit() or int(time_value) <= 0 or unit_u not in _TIMEOUT_UNITS:
        raise UnsupportedSyntax("timeout requires a positive literal duration and known unit")
    n = int(time_value)
    return f"{n * 24}h" if unit_u == "DAYS" else f"{n}{_TIMEOUT_UNITS[unit_u]}"


def parse_stage(text: str) -> StageOp | None:
    from tektonize.transformer.operations import ScopeOp, lower_body

    ops = lower_body(text)
    if ops and len(ops) == 1 and isinstance(ops[0], ScopeOp) and ops[0].kind == "stage":
        return StageOp(name=ops[0].values["name"], ops=ops[0].body)
    return None


def parse_retry(text: str) -> RetryOp | None:
    from tektonize.transformer.operations import ScopeOp, lower_body

    ops = lower_body(text)
    if ops and len(ops) == 1 and isinstance(ops[0], ScopeOp) and ops[0].kind == "retry":
        return RetryOp(attempts=ops[0].values["attempts"], body=ops[0].body)
    return None


def parse_timeout(text: str) -> TimeoutOp | None:
    from tektonize.transformer.operations import ScopeOp, lower_body

    ops = lower_body(text)
    if ops and len(ops) == 1 and isinstance(ops[0], ScopeOp) and ops[0].kind == "timeout":
        return TimeoutOp(duration=ops[0].values["duration"], body=ops[0].body)
    return None


def build_sequential_fragment(
    stages: list[StageOp],
    *,
    name: str = "converted-pipeline",
) -> PipelineFragment:
    """Wire stages as TaskRefs with ``run_after`` ordering."""
    from tektonize.tekton.task_definition import TaskDefinition
    from tektonize.transformer.operations import ops_to_task_definition

    definitions: list[TaskDefinition] = []
    refs: list[TaskRef] = []
    prev: str | None = None
    for stage in stages:
        task_name = camel_to_snake(stage.name).replace("_", "-")
        if stage.ops:
            artifact = ops_to_task_definition(stage.ops, task_name=stage.body_task or task_name)
            if not isinstance(artifact, TaskDefinition):
                raise ValueError("Nested graphs require the operation graph builder")
            definitions.append(artifact)
        ref = TaskRef(
            name=task_name,
            task_ref=stage.body_task or task_name,
            run_after=[prev] if prev else [],
        )
        refs.append(ref)
        prev = task_name
    return PipelineFragment(name=name, tasks=refs, task_definitions=definitions)


def build_parallel_fragment(
    branches: list[tuple[str, str]],
    *,
    name: str = "parallel-pipeline",
    join_name: str = "join",
) -> PipelineFragment:
    """Static parallel branches that join on a downstream task."""
    refs: list[TaskRef] = []
    branch_names: list[str] = []
    for branch_name, task_ref in branches:
        tname = camel_to_snake(branch_name).replace("_", "-")
        refs.append(TaskRef(name=tname, task_ref=task_ref or tname))
        branch_names.append(tname)
    refs.append(TaskRef(name=join_name, task_ref=join_name, run_after=list(branch_names)))
    from tektonize.tekton.task_definition import TaskDefinition, TaskStep

    join = TaskDefinition(name=join_name, steps=[TaskStep(name="join", script="true")])
    return PipelineFragment(name=name, tasks=refs, task_definitions=[join])


def apply_retry_to_task_ref(ref: TaskRef, jenkins_attempts: int) -> TaskRef:
    ref.retries = jenkins_retry_to_tekton(jenkins_attempts)
    return ref


def apply_timeout_to_task_ref(ref: TaskRef, duration: str) -> TaskRef:
    ref.timeout = duration
    return ref


def supported_when_from_param(param_name: str, equals: str) -> WhenCondition:
    """Restrict ``when`` to a supported parameter equality (not raw Python)."""
    return WhenCondition(
        input_param=param_name,
        operator="in",
        values=[equals],
    )


__all__ = [
    "CleanupOp",
    "ParallelOp",
    "RetryOp",
    "StageOp",
    "TimeoutOp",
    "apply_retry_to_task_ref",
    "apply_timeout_to_task_ref",
    "build_parallel_fragment",
    "build_sequential_fragment",
    "jenkins_retry_to_tekton",
    "normalize_timeout_duration",
    "parse_retry",
    "parse_stage",
    "parse_timeout",
    "supported_when_from_param",
]
