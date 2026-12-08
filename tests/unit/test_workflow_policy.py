import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from workflow_policy import load_policy


def test_no_policy_preserves_certified_baseline():
    policy = load_policy("")
    assert policy.active is False
    assert policy.allowed_tools("executor") is None
    assert policy.requires_approval("executor", "create_task") is False


def test_incident_policy_restricts_executor_and_requires_approval():
    path = Path(__file__).resolve().parents[2] / "examples/incident-response/workflow-policy.yaml"
    policy = load_policy(str(path))
    assert policy.active is True
    assert policy.allowed_tools("executor") == ["create_task"]
    assert policy.requires_approval("executor", "create_task") is True
    assert len(policy.checksum) == 64


def test_invalid_policy_fails_closed(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("apiVersion: invalid/v1\nkind: WorkflowPolicy\n")
    with pytest.raises(ValueError, match="apiVersion"):
        load_policy(str(path))
