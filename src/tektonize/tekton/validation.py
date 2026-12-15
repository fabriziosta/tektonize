"""Semantic checks for generated artifacts, independent of Kubernetes admission."""

from __future__ import annotations

import json
import re
from typing import Any

from tektonize.tekton.pipeline_fragment import PipelineFragment
from tektonize.tekton.task_definition import TaskDefinition

_REFERENCE = re.compile(r"\$\((params|workspaces|results|tasks)\.([^)]+)\)")


def _names(items: list[dict[str, Any]], kind: str) -> set[str]:
    names = [item["name"] for item in items]
    if len(names) != len(set(names)):
        raise ValueError(f"Duplicate {kind} names")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name) for name in names):
        raise ValueError(f"Invalid {kind} name")
    return set(names)


def validate_artifact(
    artifact: TaskDefinition | PipelineFragment, *, require_bindings: bool = False
) -> None:
    if require_bindings and artifact.requirements:
        raise ValueError(
            "Unresolved artifact requirements: " + json.dumps(artifact.requirements, sort_keys=True)
        )
    definitions = (
        artifact.task_definitions if isinstance(artifact, PipelineFragment) else [artifact]
    )
    _names([{"name": task.name} for task in definitions], "task definition")
    for task in definitions:
        params = _names(task.params, "parameter")
        workspaces = _names(task.workspaces, "workspace")
        results = _names(task.results, "result")
        _names([{"name": step.name} for step in task.steps], "step")
        if not task.steps:
            raise ValueError("Task requires executable steps")
        for step in task.steps:
            if set(step.env) & set(step.env_value_from):
                raise ValueError("Environment variable has both value and valueFrom")
            for scope, reference in _REFERENCE.findall(json.dumps(step.to_dict())):
                name = reference.split(".")[0]
                allowed = {"params": params, "workspaces": workspaces, "results": results}
                if scope == "tasks" or name not in allowed[scope]:
                    raise ValueError(f"Undeclared {scope} reference: {reference}")
    if not isinstance(artifact, PipelineFragment):
        return
    refs = [*artifact.tasks, *artifact.finally_tasks]
    names = _names([{"name": ref.name} for ref in refs], "pipeline task")
    task_by_name = {task.name: task for task in definitions}
    refs_by_name = {ref.name: ref for ref in refs}
    params = set(artifact.required_params) | set(artifact.optional_params)
    dependencies: dict[str, set[str]] = {}
    for ref in refs:
        if (ref.task_ref or ref.name) not in task_by_name:
            raise ValueError("Task reference has no definition: " + ref.name)
        definition = task_by_name[ref.task_ref or ref.name]
        if set(ref.params) - {param["name"] for param in definition.params}:
            raise ValueError("Unknown task parameter binding: " + ref.name)
        required = {param["name"] for param in definition.params if "default" not in param}
        if required - set(ref.params):
            raise ValueError("Missing task parameter binding: " + ref.name)
        if {item["name"] for item in definition.workspaces} - {
            item["name"] for item in ref.workspaces
        }:
            raise ValueError("Missing task workspace binding: " + ref.name)
        if any(binding["workspace"] not in artifact.workspaces for binding in ref.workspaces):
            raise ValueError("Undeclared pipeline workspace")
        dependencies[ref.name] = set(ref.run_after)
        for scope, reference in _REFERENCE.findall(json.dumps(ref.to_dict())):
            if scope == "params" and reference not in params:
                raise ValueError("Undeclared pipeline parameter: " + reference)
            if scope == "tasks":
                match = re.fullmatch(r"([^.]+)\.results\.([^.]+)", reference)
                if not match or match[1] not in refs_by_name:
                    raise ValueError("Unknown result producer: " + reference)
                producer = refs_by_name[match[1]]
                producer_task = task_by_name[producer.task_ref or producer.name]
                if match[2] not in {result["name"] for result in producer_task.results}:
                    raise ValueError("Undeclared task result: " + reference)
                dependencies[ref.name].add(match[1])
        if dependencies[ref.name] - names:
            raise ValueError("Unknown graph dependency: " + ref.name)
    seen: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise ValueError("Cyclic task dependencies")
        if name in seen:
            return
        visiting.add(name)
        for dependency in dependencies[name]:
            visit(dependency)
        visiting.remove(name)
        seen.add(name)

    for name in dependencies:
        visit(name)
