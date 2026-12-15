"""Declarative external choices, separate from source semantics and secret values."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from tektonize.tekton.pipeline_fragment import PipelineFragment
from tektonize.tekton.task_definition import TaskDefinition


def validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    allowed = {"version", "credentials", "images", "capabilities", "workspaces"}
    if not isinstance(profile, dict) or set(profile) - allowed:
        raise ValueError("Unknown binding profile fields")
    if profile.get("version", 1) != 1:
        raise ValueError("Unsupported binding profile version")
    for section in allowed - {"version"}:
        if not isinstance(profile.get(section, {}), dict):
            raise ValueError(f"{section} must be a mapping")
    for logical, binding in profile.get("credentials", {}).items():
        if (
            not isinstance(logical, str)
            or not isinstance(binding, dict)
            or set(binding) != {"secret_name", "keys"}
        ):
            raise ValueError("Credential bindings require only secret_name and keys")
        if (
            not isinstance(binding["secret_name"], str)
            or not binding["secret_name"]
            or not isinstance(binding["keys"], dict)
            or any(not isinstance(v, str) or not v for v in binding["keys"].values())
        ):
            raise ValueError("Invalid Secret reference")
        roles = {
            "variable",
            "usernameVariable",
            "passwordVariable",
            "keyFileVariable",
            "passphraseVariable",
        }
        if set(binding["keys"]) - roles:
            raise ValueError("Unknown credential key role")
    for image in profile.get("images", {}).values():
        if not isinstance(image, str) or not image:
            raise ValueError("Images must be nonempty strings")
    for capabilities in profile.get("capabilities", {}).values():
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            raise ValueError("Capabilities must be lists of names")
    for workspace in profile.get("workspaces", {}).values():
        if (
            not isinstance(workspace, dict)
            or set(workspace) - {"name", "sub_path"}
            or not isinstance(workspace.get("name"), str)
            or not workspace["name"]
        ):
            raise ValueError("Workspace settings accept name and optional sub_path")
        subpath = workspace.get("sub_path", "")
        if not isinstance(subpath, str) or subpath.startswith("/") or ".." in subpath.split("/"):
            raise ValueError("Workspace sub_path must remain relative")
    return copy.deepcopy(profile)


def load_profile(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    import yaml

    return validate_profile(yaml.safe_load(path.read_text(encoding="utf-8")))


def apply_profile(
    artifact: TaskDefinition | PipelineFragment, profile: dict[str, Any]
) -> TaskDefinition | PipelineFragment:
    profile = validate_profile(profile)
    result = artifact.bind_credentials(profile.get("credentials", {}))
    tasks = result.task_definitions if isinstance(result, PipelineFragment) else [result]
    images = profile.get("images", {})
    removed_params: set[str] = set()
    for task in tasks:
        replacements = {}
        remaining = []
        for requirement in task.requirements:
            if requirement["kind"] == "container_image" and requirement["container"] in images:
                removed_params.add(requirement["param"])
                replacements["$(params." + requirement["param"] + ")"] = images[
                    requirement["container"]
                ]
                task.params = [p for p in task.params if p["name"] != requirement["param"]]
                if isinstance(result, PipelineFragment):
                    for ref in [*result.tasks, *result.finally_tasks]:
                        if ref.task_ref == task.name:
                            ref.params.pop(requirement["param"], None)
                continue
            remaining.append(requirement)
        for step in task.steps:
            step.image = replacements.get(step.image, images.get(step.image, step.image))
        task.requirements = []
        for requirement in remaining:
            if requirement["kind"] == "runtime_capabilities":
                image = replacements.get(
                    requirement["image"], images.get(requirement["image"], requirement["image"])
                )
                requirement["image"] = image
                missing = set(requirement["requires"]) - set(
                    profile.get("capabilities", {}).get(image, [])
                )
                if not missing:
                    continue
                requirement["requires"] = sorted(missing)
            task.requirements.append(requirement)
    if isinstance(result, PipelineFragment):
        used = {
            p
            for ref in [*result.tasks, *result.finally_tasks]
            for p, value in ref.params.items()
            if value == "$(params." + p + ")"
        }
        result.required_params = [
            p for p in result.required_params if p not in removed_params or p in used
        ]
        for old, settings in profile.get("workspaces", {}).items():
            if old not in result.workspaces:
                continue
            result.workspaces[result.workspaces.index(old)] = settings["name"]
            for ref in [*result.tasks, *result.finally_tasks]:
                for workspace in ref.workspaces:
                    if workspace["workspace"] == old:
                        workspace["workspace"] = settings["name"]
                        if settings.get("sub_path"):
                            workspace["subPath"] = settings["sub_path"]
    elif profile.get("workspaces"):
        # A Task declares workspace slots. Binding/renaming the external slot belongs
        # to its caller; retain those choices for the future job invoker.
        result.annotations["tektonize.dev/workspace-bindings"] = json.dumps(
            profile["workspaces"], sort_keys=True
        )
    return result


def requirements_template(requirements: list[dict[str, Any]]) -> dict[str, Any]:
    template: dict[str, Any] = {
        "version": 1,
        "credentials": {},
        "images": {},
        "capabilities": {},
        "workspaces": {"shared-workspace": {"name": "shared-workspace"}},
    }
    for requirement in requirements:
        if requirement["kind"] == "credential":
            credential = template["credentials"].setdefault(
                requirement["credential_id"], {"secret_name": "", "keys": {}}
            )
            credential["keys"].update({key: "" for key in requirement["variables"]})
        elif requirement["kind"] == "container_image":
            template["images"][requirement["container"]] = ""
        elif requirement["kind"] == "runtime_capabilities":
            # Requirements are not evidence that an image supplies them.
            template["capabilities"].setdefault(requirement["image"], [])
    return {"profile": template, "requirements": requirements}
