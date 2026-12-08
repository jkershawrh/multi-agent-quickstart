import asyncio
import io
import sys
import zipfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from fastapi.testclient import TestClient

import mcp_server
import orchestrator


class FakeA2AClient:
    def __init__(self):
        self.calls = []

    async def send_task(self, agent_name, text, model_override="", endpoint_override="", governance=None):
        self.calls.append((agent_name, governance))
        return {
            "result": {"artifacts": [{"parts": [{"text": f"{agent_name} completed"}]}]}
        }


def test_governed_incident_pauses_before_executor(monkeypatch):
    policy = Path(__file__).resolve().parents[2] / "examples/incident-response/workflow-policy.yaml"
    monkeypatch.setenv("WORKFLOW_POLICY_PATH", str(policy))
    client = FakeA2AClient()
    response = asyncio.run(orchestrator.execute_workflow(
        client, "Investigate REC-001 and create a remediation task", "comprehensive"
    ))
    assert response.status == "pending_approval"
    assert [call[0] for call in client.calls] == ["research", "analyst"]
    assert response.approval["tool"] == "create_task"
    assert "query" not in response.approval


def test_baseline_remains_backward_compatible(monkeypatch):
    monkeypatch.delenv("WORKFLOW_POLICY_PATH", raising=False)
    client = FakeA2AClient()
    response = asyncio.run(orchestrator.execute_workflow(
        client, "Investigate REC-001 and create task for remediation", "comprehensive"
    ))
    assert response.status == "completed"
    assert [call[0] for call in client.calls] == ["research", "analyst", "executor"]
    assert response.policy["active"] is False


def test_mcp_denies_tool_outside_agent_allow_list():
    response = TestClient(mcp_server.app).post("/mcp", json={
        "jsonrpc": "2.0", "id": "deny", "method": "tools/call",
        "params": {"name": "lookup_record", "arguments": {"record_id": "REC-001"},
                   "caller": "executor", "allowed_tools": ["create_task"]},
    })
    assert response.json()["error"]["message"] == "policy_denied"


def test_proof_pack_is_allowlisted_and_contains_no_runtime_credentials(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "sk-must-not-appear")
    orchestrator.workflow_evidence["wf-proof"] = {
        "workflow_id": "wf-proof", "status": "completed",
        "steps": [{"result": "accidental sk-must-not-appear and Bearer token-value"}],
    }

    async def collect():
        response = await orchestrator.proof_pack("wf-proof")
        chunks = [chunk async for chunk in response.body_iterator]
        return b"".join(chunks)

    payload = asyncio.run(collect())
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert {
            "manifest.json", "baseline-workflow-summary.json",
            "governed-workflow-summary.json", "workflow-policy.json",
            "reviewer-profile.json", "agent-card.json", "allowed-mcp-tools.json",
            "routing-evidence.json", "agent-step-evidence.json",
            "guardrail-denial-evidence.json",
            "README.md", "reproduce.md", "checksums.sha256",
        } == set(archive.namelist())
        contents = "\n".join(archive.read(name).decode() for name in archive.namelist())
        assert "sk-must-not-appear" not in contents
        assert "token-value" not in contents
