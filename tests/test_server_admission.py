"""Optional admission check against an explicitly selected disposable test context.

Set both TEKTONIZE_ADMISSION_CONTEXT and TEKTONIZE_ADMISSION_NAMESPACE to opt in.
This uses server dry-run only; it does not create resources or run workload code.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_automation_acceptance import factory


@pytest.mark.skipif(
    not (
        os.environ.get("TEKTONIZE_ADMISSION_CONTEXT")
        and os.environ.get("TEKTONIZE_ADMISSION_NAMESPACE")
    ),
    reason="No explicit Tekton admission test context and namespace configured",
)
def test_generated_pipeline_server_admission(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        "stage('build') { sh('echo build') }; parallel(left:{ sh('echo left') },right:{ sh('echo right') })",
    )
    subprocess.run(
        [
            "kubectl",
            "--context",
            os.environ["TEKTONIZE_ADMISSION_CONTEXT"],
            "--namespace",
            os.environ["TEKTONIZE_ADMISSION_NAMESPACE"],
            "apply",
            "--dry-run=server",
            "-f",
            "-",
        ],
        input=json.dumps(graph.to_pipeline()),
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
