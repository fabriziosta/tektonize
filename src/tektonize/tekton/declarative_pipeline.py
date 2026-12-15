"""Inspectable Declarative structure with bounded, explicit execution factories.

Source expressions are data; construction never runs Groovy or its commands.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from tektonize.tekton.param_schema import ParamSchema
from tektonize.tekton.pipeline_fragment import PipelineFragment
from tektonize.tekton.task_definition import TaskDefinition


@dataclass
class DeclarativePipeline:
    """Lossless directive tree, parameter declarations and stage-body analyses."""

    name: str
    structure: list[dict[str, Any]] = field(default_factory=list)
    parameter_declarations: list[dict[str, Any]] = field(default_factory=list)
    stage_bodies: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    source: dict[str, Any] = field(default_factory=dict)
    default_image: str = "ubuntu:22.04"
    binding_profile: dict[str, Any] = field(default_factory=dict)
    execution: dict[str, Any] = field(default_factory=dict)
    dependencies: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeclarativePipeline:
        return cls(**copy.deepcopy(data))

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        return asdict(self)

    @property
    def stages(self) -> list[dict[str, Any]]:
        """Stage identities are structural paths, so duplicate labels stay distinct."""
        return self.stage_bodies

    @property
    def param_schema(self) -> ParamSchema:
        names = [p["name"] for p in self.parameter_declarations if p.get("name") and p.get("type")]
        return ParamSchema(
            required=sorted(set(names)), declarations=copy.deepcopy(self.parameter_declarations)
        )

    def build_stage_body(
        self,
        stage_id: str,
        *,
        inputs: dict[str, Any] | None = None,
        binding_profile: dict[str, Any] | None = None,
    ) -> TaskDefinition:
        """Build only the selected ``steps`` body, with explicit captured inputs.

        This deliberately does not execute the preamble, agent, when, options or
        post directives. Those remain in ``structure`` for later migration. No
        source defaults or caller/job parameter values are implicitly bound.
        """
        from tektonize.tekton.binding_profile import apply_profile
        from tektonize.tekton.validation import validate_artifact
        from tektonize.transformer.artifact_builder import build_artifact

        stage = next((s for s in self.stage_bodies if s["id"] == stage_id), None)
        if stage is None:
            raise KeyError("Unknown stage identity: " + stage_id)
        if stage["status"] != "supported":
            raise NotImplementedError("; ".join(b["message"] for b in stage["blockers"]))
        bindings = dict(inputs or {})
        missing = set(stage["required_inputs"]) - set(bindings)
        if missing:
            raise ValueError("Missing stage inputs: " + ", ".join(sorted(missing)))
        artifact = build_artifact(
            stage["operations"],
            bindings=bindings,
            task_name=stage["task_name"],
            image=self.default_image,
            source_method=self.name + ":" + stage_id,
        )
        if not isinstance(artifact, TaskDefinition):
            raise NotImplementedError("Stage body expands to a graph; isolated Tasks only")
        artifact = apply_profile(
            artifact, self.binding_profile if binding_profile is None else binding_profile
        )
        assert isinstance(artifact, TaskDefinition)
        validate_artifact(artifact)
        return artifact

    def build(
        self,
        *,
        inputs: dict[str, Any] | None = None,
        binding_profile: dict[str, Any] | None = None,
    ) -> PipelineFragment:
        """Build a supported sequential lifecycle in one Task with shared state."""
        from tektonize.tekton.binding_profile import apply_profile
        from tektonize.tekton.pipeline_fragment import PipelineFragment, TaskRef
        from tektonize.tekton.validation import validate_artifact
        from tektonize.transformer.artifact_builder import build_artifact

        if self.execution.get("status") != "supported":
            reasons = "; ".join(b["message"] for b in self.execution.get("blockers", []))
            raise NotImplementedError("Declarative lifecycle is blocked: " + reasons)
        bindings = dict(inputs or {})
        missing = set(self.execution["required_inputs"]) - bindings.keys()
        if missing:
            raise ValueError("Missing pipeline inputs: " + ", ".join(sorted(missing)))
        task = build_artifact(
            self.execution["operations"],
            bindings=bindings,
            task_name=self.execution["task_name"],
            image=self.default_image,
            source_method=self.name,
        )
        if not isinstance(task, TaskDefinition) or len(task.steps) != 1:
            raise NotImplementedError("Declarative lifecycle requires one execution image")
        task.annotations["tektonize.dev/declarative-execution"] = "sequential-shared-state"
        fragment = PipelineFragment(
            name=task.name,
            description="Sequential Declarative lifecycle with shared state in one Task",
            workspaces=["shared-workspace"],
            required_params=[p["name"] for p in task.params],
            task_definitions=[task],
            tasks=[
                TaskRef(
                    name=task.name,
                    params={p["name"]: "$(params." + p["name"] + ")" for p in task.params},
                    workspaces=[{"name": "shared-workspace", "workspace": "shared-workspace"}],
                )
            ],
        )
        artifact = apply_profile(
            fragment, self.binding_profile if binding_profile is None else binding_profile
        )
        assert isinstance(artifact, PipelineFragment)
        validate_artifact(artifact)
        return artifact

    def to_pipeline(
        self,
        *,
        inputs: dict[str, Any] | None = None,
        binding_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.build(inputs=inputs, binding_profile=binding_profile).to_pipeline()
