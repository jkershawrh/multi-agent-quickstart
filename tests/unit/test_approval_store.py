import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from approval_store import ApprovalStore


def test_approval_decision_is_idempotent_and_public_view_hides_query():
    store = ApprovalStore()
    item = store.create("wf-1", "secret-free incident text", "incident-commander", "abc")
    first = store.decide(item["approval_id"], "approved")
    second = store.decide(item["approval_id"], "denied")
    assert first["status"] == second["status"] == "approved"
    assert "query" not in store.list_public()[0]


def test_execution_can_be_claimed_only_once():
    store = ApprovalStore()
    item = store.create("wf-1", "incident", "incident-commander", "abc")
    _, first = store.claim_execution(item["approval_id"])
    current, second = store.claim_execution(item["approval_id"])
    assert first is True
    assert second is False
    assert current["status"] == "executing"
