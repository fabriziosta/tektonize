"""Tekton TaskDefinition and TaskStep dataclasses.

These are the target types that converted step classes will return.
A TaskDefinition represents a single reusable Tekton Task (one or more steps).
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

# Overridable via ``Converter(default_image=…)`` / ``--default-image``.
DEFAULT_TASK_IMAGE = "ubuntu:22.04"


def _default_task_image() -> str:
    return DEFAULT_TASK_IMAGE


@dataclass
class TaskStep:
    """A single step within a Tekton Task."""

    name: str = ""
    image: str = field(default_factory=_default_task_image)
    script: str = ""
    command: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    env_value_from: dict[str, dict[str, Any]] = field(default_factory=dict)
    volume_mounts: list[dict[str, Any]] = field(default_factory=list)
    env_from_secrets: list[str] = field(default_factory=list)
    working_dir: str = "$(workspaces.shared-workspace.path)"
    on_error: str = ""  # "continue" or empty
    timeout: str = ""
    resources: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"name": self.name}
        if self.image:
            result["image"] = self.image
        if self.script:
            result["script"] = self.script
        if self.command:
            result["command"] = self.command
        if self.args:
            result["args"] = self.args
        if self.env:
            result["env"] = [{"name": k, "value": v} for k, v in self.env.items()]
        if self.env_value_from:
            result.setdefault("env", []).extend(
                {"name": k, "valueFrom": v} for k, v in self.env_value_from.items()
            )
        if self.volume_mounts:
            result["volumeMounts"] = self.volume_mounts
        if self.env_from_secrets:
            # Logical secret names → Tekton envFrom secretRef objects.
            result["envFrom"] = [
                {"secretRef": {"name": name}} if isinstance(name, str) else name
                for name in self.env_from_secrets
            ]
        if self.working_dir:
            result["workingDir"] = self.working_dir
        if self.on_error:
            result["onError"] = self.on_error
        if self.timeout:
            result["timeout"] = self.timeout
        if self.resources:
            result["computeResources"] = self.resources
        return result


@dataclass
class TaskDefinition:
    """A complete Tekton Task definition."""

    name: str = ""
    description: str = ""
    steps: list[TaskStep] = field(default_factory=list)
    params: list[dict[str, Any]] = field(default_factory=list)
    results: list[dict[str, str]] = field(default_factory=list)
    workspaces: list[dict[str, str]] = field(default_factory=list)
    volumes: list[dict[str, Any]] = field(default_factory=list)
    step_template: dict[str, Any] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)
    requirements: list[dict[str, Any]] = field(default_factory=list)
    source_class: str = ""
    source_method: str = ""

    def to_dict(self) -> dict[str, Any]:
        spec: dict[str, Any] = {}
        if self.description:
            spec["description"] = self.description
        if self.params:
            spec["params"] = self.params
        if self.results:
            spec["results"] = self.results
        if self.workspaces:
            spec["workspaces"] = self.workspaces
        if self.volumes:
            spec["volumes"] = self.volumes
        if self.step_template:
            spec["stepTemplate"] = self.step_template
        spec["steps"] = [s.to_dict() for s in self.steps]

        annotations = dict(self.annotations)
        if self.requirements:
            annotations["tektonize.dev/requirements"] = json.dumps(
                self.requirements, sort_keys=True
            )
        return {
            "apiVersion": "tekton.dev/v1",
            "kind": "Task",
            "metadata": {
                "name": self.name,
                **({"labels": self.labels} if self.labels else {}),
                **({"annotations": annotations} if annotations else {}),
            },
            "spec": spec,
        }

    def bind_credentials(self, bindings: dict[str, dict[str, Any]]) -> TaskDefinition:
        """Return a copy with logical IDs bound once to Secret names and keys.

        Example: {"login": {"secret_name": "ci-login", "keys":
        {"usernameVariable": "user", "passwordVariable": "password"}}}.
        """
        task = copy.deepcopy(self)
        remaining = []
        for requirement in task.requirements:
            credential = requirement.get("credential_id")
            if requirement.get("kind") != "credential" or credential not in bindings:
                remaining.append(requirement)
                continue
            binding = bindings[credential]
            name = binding.get("secret_name")
            keys = binding.get("keys", {})
            if not name or set(requirement["variables"]) - set(keys):
                raise ValueError(f"Incomplete Secret binding for {credential}")
            for index in requirement["steps"]:
                step = task.steps[index]
                for role, variable in requirement["variables"].items():
                    env_name = requirement.get("env_names", {}).get(variable, variable)
                    if env_name in step.env and not requirement.get("runtime"):
                        continue
                    if role in {"keyFileVariable"} or requirement["binding_kind"] == "file":
                        volume = "credential-" + str(len(task.volumes))
                        mount = "/tektonize/credentials/" + volume
                        task.volumes.append(
                            {
                                "name": volume,
                                "secret": {
                                    "secretName": name,
                                    "items": [{"key": keys[role], "path": "value"}],
                                },
                            }
                        )
                        step.volume_mounts.append(
                            {"name": volume, "mountPath": mount, "readOnly": True}
                        )
                        step.env[env_name] = mount + "/value"
                    else:
                        step.env_value_from[env_name] = {
                            "secretKeyRef": {"name": name, "key": keys[role]}
                        }
        task.requirements = remaining
        return task
