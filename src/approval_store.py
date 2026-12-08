"""Per-process approval state for the compact, single-pod workshop runtime."""

from __future__ import annotations

import time
import uuid


class ApprovalStore:
    def __init__(self) -> None:
        self._items: dict[str, dict] = {}

    def create(self, workflow_id: str, query: str, reviewer: str, policy_checksum: str) -> dict:
        approval_id = str(uuid.uuid4())
        item = {
            "approval_id": approval_id,
            "workflow_id": workflow_id,
            "status": "pending",
            "agent": "executor",
            "tool": "create_task",
            "reviewer_profile": reviewer,
            "reason": "Risky remediation requires human approval",
            "query": query,
            "policy_checksum": policy_checksum,
            "created_at": int(time.time()),
        }
        self._items[approval_id] = item
        return item.copy()

    def list_public(self) -> list[dict]:
        return [self.public(item) for item in self._items.values()]

    def get(self, approval_id: str) -> dict | None:
        item = self._items.get(approval_id)
        return item.copy() if item else None

    def decide(self, approval_id: str, decision: str) -> dict | None:
        item = self._items.get(approval_id)
        if not item:
            return None
        if item["status"] == "pending":
            item["status"] = decision
            item["decided_at"] = int(time.time())
        return item.copy()

    def claim_execution(self, approval_id: str) -> tuple[dict | None, bool]:
        item = self._items.get(approval_id)
        if not item:
            return None, False
        if item["status"] != "pending":
            return item.copy(), False
        item["status"] = "executing"
        item["decided_at"] = int(time.time())
        return item.copy(), True

    def complete(self, approval_id: str, result: str) -> dict:
        item = self._items[approval_id]
        item["result"] = result
        item["status"] = "completed"
        return item.copy()

    @staticmethod
    def public(item: dict) -> dict:
        return {key: value for key, value in item.items() if key != "query"}
