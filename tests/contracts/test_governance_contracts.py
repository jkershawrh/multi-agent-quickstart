import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_governance_schemas_are_versioned_draft_2020_12():
    for name in ("workflow-policy", "reviewer-profile", "proof-pack"):
        schema = json.loads((ROOT / f"contracts/{name}.schema.json").read_text())
        assert schema["$schema"].endswith("2020-12/schema")
        assert schema["$id"].endswith("/1.0.0")
        assert schema["required"]


def test_example_policy_matches_versioned_contract_shape():
    document = yaml.safe_load(
        (ROOT / "examples/incident-response/workflow-policy.yaml").read_text()
    )
    assert document["apiVersion"] == "agents.launchpad.redhat.com/v1alpha1"
    assert document["kind"] == "WorkflowPolicy"
    assert document["spec"]["tools"]["executor"]["allow"] == ["create_task"]
    assert document["spec"]["approvals"][0]["action"] == "require-approval"
