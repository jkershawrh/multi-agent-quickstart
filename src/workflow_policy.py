"""Versioned workflow governance policy loader."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class WorkflowPolicy:
    name: str = "certified-baseline"
    api_version: str = "agents.launchpad.redhat.com/v1alpha1"
    tools: dict[str, list[str]] = field(default_factory=dict)
    approval_tools: frozenset[str] = frozenset()
    reviewer_profile: str = "incident-commander"
    source: str = "baseline"
    checksum: str = "baseline"

    @property
    def active(self) -> bool:
        return self.source != "baseline"

    def allowed_tools(self, agent: str) -> list[str] | None:
        return self.tools.get(agent)

    def requires_approval(self, agent: str, tool: str) -> bool:
        return agent == "executor" and tool in self.approval_tools

    def public_dict(self) -> dict:
        return {
            "api_version": self.api_version,
            "name": self.name,
            "active": self.active,
            "reviewer_profile": self.reviewer_profile,
            "allowed_tools": self.tools,
            "approval_tools": sorted(self.approval_tools),
            "checksum": self.checksum,
        }


def load_policy(path: str | None = None) -> WorkflowPolicy:
    policy_path = path if path is not None else os.environ.get("WORKFLOW_POLICY_PATH", "")
    if not policy_path or not Path(policy_path).exists():
        return WorkflowPolicy()
    raw = Path(policy_path).read_bytes()
    document = yaml.safe_load(raw) or {}
    if document.get("apiVersion") != "agents.launchpad.redhat.com/v1alpha1":
        raise ValueError("unsupported workflow policy apiVersion")
    if document.get("kind") != "WorkflowPolicy":
        raise ValueError("workflow policy kind must be WorkflowPolicy")
    spec = document.get("spec") or {}
    normalized: dict[str, list[str]] = {}
    for agent, rule in (spec.get("tools") or {}).items():
        allow = (rule or {}).get("allow")
        if not isinstance(allow, list) or not all(isinstance(item, str) for item in allow):
            raise ValueError(f"tools.{agent}.allow must be a string list")
        normalized[str(agent)] = list(dict.fromkeys(allow))
    approvals = spec.get("approvals") or []
    approval_tools = {
        item["tool"] for item in approvals
        if isinstance(item, dict) and item.get("action") == "require-approval" and item.get("tool")
    }
    reviewer = next(
        (item.get("reviewerProfile") for item in approvals if isinstance(item, dict) and item.get("reviewerProfile")),
        "incident-commander",
    )
    return WorkflowPolicy(
        name=(document.get("metadata") or {}).get("name", "workflow-policy"),
        tools=normalized,
        approval_tools=frozenset(approval_tools),
        reviewer_profile=reviewer,
        source=str(Path(policy_path)),
        checksum=hashlib.sha256(raw).hexdigest(),
    )
