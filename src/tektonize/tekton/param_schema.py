"""Parameter schema, secret references, and workspace references for Tekton tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SecretRef:
    """Logical credential requirement for a task step.

    ``secret_name`` is the *external* Kubernetes Secret name the user must
    supply. An empty name is a binding requirement, not a deployable object —
    ``to_dict()`` omits ``secretName`` until it is set. Optional ``env_bindings``
    map env var → secret key for explicit key refs.
    """

    secret_name: str = ""
    keys: list[str] = field(default_factory=list)
    env_prefix: str = ""
    optional: bool = False
    # Jenkins credential id (logical) — never used as a K8s secret name.
    credential_id: str = ""
    binding_kind: str = ""
    env_bindings: dict[str, str] = field(default_factory=dict)

    @property
    def is_resolved(self) -> bool:
        return bool(self.secret_name.strip())

    def to_dict(self) -> dict[str, Any]:
        """Serializable shape; omits empty secretName (unresolved binding)."""
        result: dict[str, Any] = {}
        if self.secret_name.strip():
            result["secretName"] = self.secret_name
        else:
            result["unresolved"] = True
            if self.credential_id:
                result["credentialId"] = self.credential_id
            if self.binding_kind:
                result["bindingKind"] = self.binding_kind
        if self.keys:
            result["keys"] = self.keys
        if self.env_bindings:
            if self.is_resolved:
                result["env"] = [
                    {
                        "name": env,
                        "valueFrom": {
                            "secretKeyRef": {
                                "name": self.secret_name,
                                "key": key,
                                "optional": self.optional,
                            }
                        },
                    }
                    for env, key in self.env_bindings.items()
                ]
            else:
                result["envBindings"] = dict(self.env_bindings)
        if self.env_prefix:
            result["envPrefix"] = self.env_prefix
        if self.optional:
            result["optional"] = True
        return result


@dataclass
class WorkspaceRef:
    """Reference to a Tekton workspace."""

    name: str = ""
    description: str = ""
    optional: bool = False
    mount_path: str = ""
    read_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"name": self.name}
        if self.description:
            result["description"] = self.description
        if self.optional:
            result["optional"] = True
        if self.mount_path:
            result["mountPath"] = self.mount_path
        if self.read_only:
            result["readOnly"] = True
        return result


@dataclass
class ParamSchema:
    """Parameter schema for a Tekton task or pipeline fragment."""

    required: list[str] = field(default_factory=list)
    optional: dict[str, str] = field(default_factory=dict)
    secrets: list[SecretRef] = field(default_factory=list)
    workspaces: list[WorkspaceRef] = field(default_factory=list)
    # Jenkins declaration metadata, including literal defaults or unresolved source
    # expressions. Kept separate from bound Tekton defaults and job values.
    declarations: list[dict[str, Any]] = field(default_factory=list)

    def to_params_list(self) -> list[dict[str, Any]]:
        params = []
        for name in self.required:
            params.append({"name": name, "type": "string"})
        for name, default in self.optional.items():
            params.append({"name": name, "type": "string", "default": default})
        return params
