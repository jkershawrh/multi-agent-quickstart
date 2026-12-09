# Applying the multi-agent quickstart across industry verticals

The quickstart ships as a generic research -> analyst -> executor
workflow. The [customization model](../README.md#customize-for-your-domain)
is deliberately narrow: three files carry all the domain logic, and the
orchestrator, semantic router, A2A discovery, MCP contract, auth
middleware, guardrails, tracing, and Helm chart stay untouched for every
vertical.

| Customization point | File | What changes per vertical |
| --- | --- | --- |
| Agent personas and skills | `src/agent.py` (`AGENT_CONFIGS`, `DEMO_RESPONSES`) | Agent names, skills, descriptions, demo responses |
| Domain tools | `src/mcp_server.py` | The three MCP tools and their data |
| Service naming and wiring | `docker-compose.yml` / `chart/values.yaml` | Service names, environment variables |

The verticals below show the same three files mapped to six industries.
Each mapping keeps the shape that the generic stacks validated: 2-3
specialist agents with one or two skills each, two or three MCP tools
that feed them real data, and a sequential workflow (semantic routing
chooses its depth). These are adaptation patterns for the validated
platform -- vertical-specific deployments still need their own domain
validation, and none of the compliance notes below are certifications.

---

## Healthcare provider

A patient-services workflow triages incoming requests, checks them
against clinical guidelines, and books the resulting actions.

```python
# src/agent.py
AGENT_CONFIGS = {
    "intake": {
        "description": "Triage patient requests and summarize the clinical context.",
        "skills": [AgentSkill(id="triage", name="Triage Request", description="Classify urgency and extract the clinical question")],
    },
    "clinical_reviewer": {
        "description": "Review triaged requests against clinical guidelines.",
        "skills": [AgentSkill(id="review", name="Review Guidelines", description="Match the request to relevant care guidelines")],
    },
    "coordinator": {
        "description": "Book appointments and create follow-up tasks.",
        "skills": [AgentSkill(id="book", name="Book Appointment", description="Create the appointment or follow-up task")],
    },
}
```

```python
# src/mcp_server.py -- tool sketch
lookup_patient_record(record_id)     # FHIR-backed read model (no PHI writes)
search_clinical_guidelines(query)    # care-pathway knowledge base
create_care_task(title, priority)    # scheduler write model
```

Platform notes:

- **Guardrails carry this vertical.** The validated regex stub flags
  email/phone/SSN; production healthcare needs the TrustyAI Guardrails
  Orchestrator upgrade path (see the blueprint table) plus a Business
  Associates Agreement review before any PHI flows.
- **Confidential computing earns its keep.** Running the coordinator
  inside a `kata-cc` Intel TDX confidential VM (the validated Track 3
  path) keeps the processing enclave hardware-isolated from cluster
  operators -- a good default for PHI-touching workloads.
- **Model choice:** Granite's instruction-tuned family is a sensible
  starting point; medically-tuned variants need clinical validation
  before production use.

## Banking and securities

A fraud-operations workflow investigates flagged transactions, assesses
exposure, and opens cases.

```python
AGENT_CONFIGS = {
    "fraud_analyst": {
        "description": "Investigate flagged transactions and assemble the evidence trail.",
        "skills": [AgentSkill(id="investigate", name="Investigate Transaction", description="Pull transaction and account history")],
    },
    "risk_reviewer": {
        "description": "Assess exposure and recommend holds or releases.",
        "skills": [AgentSkill(id="assess", name="Assess Risk", description="Score the case and recommend action")],
    },
    "case_actioner": {
        "description": "Place holds and open cases in the case-management system.",
        "skills": [AgentSkill(id="act", name="Open Case", description="Apply the recommended action and file the case")],
    },
}
```

```python
lookup_transaction(transaction_id)   # payments read model
screen_counterparty(name)            # watchlist / AML screening service
create_case(title, priority)         # case-management write model
```

Platform notes:

- **Audit trails are the compliance core.** The blueprint's MLflow
  tracing row (not implemented in this quickstart, documented as an
  upgrade path) is the natural place to keep the complete decision
  record for SOX/AML review.
- **Confidential computing for data sovereignty:** cross-border
  processing rules map cleanly to running each jurisdiction's agents in
  its own TDX confidential VMs.
- Guardrails should treat every tool response as PII-adjacent: keep
  output screening on (the validated default).

## Telecommunications

The generic demo is already a telco NOC workflow in disguise (the
EMEA error-spike investigation is a network-incident narrative).
Formalize it:

```python
AGENT_CONFIGS = {
    "noc_investigator": {
        "description": "Investigate network incidents and correlate alarms.",
        "skills": [AgentSkill(id="investigate", name="Investigate Incident", description="Correlate alarms and recent changes")],
    },
    "impact_analyst": {
        "description": "Assess customer impact and prioritize.",
        "skills": [AgentSkill(id="analyze", name="Analyze Impact", description="Score blast radius and urgency")],
    },
    "remediation_bot": {
        "description": "Execute runbooks and open maintenance tickets.",
        "skills": [AgentSkill(id="execute", name="Execute Runbook", description="Run the remediation runbook and file the ticket")],
    },
}
```

```python
lookup_incident(incident_id)         # fault-management read model
search_runbooks(query)               # operational knowledge base
create_maintenance_task(title, priority)
```

Platform notes:

- **Cost-tiered routing matters at NOC scale:** the validated
  SIMPLE/COMPLEX classifier keeps routine status checks on the small
  model tier while paying for deep investigation only when needed.
- Latency-sensitive triage benefits from the on-prem CPU profile
  (single-digit-second workflows on one Xeon) rather than remote MaaS.

## Manufacturing

A quality workflow traces defects to causes and raises work orders.

```python
AGENT_CONFIGS = {
    "quality_investigator": {
        "description": "Trace defect reports to line, lot, and process step.",
        "skills": [AgentSkill(id="trace", name="Trace Defect", description="Find the lot and process step behind the defect")],
    },
    "process_analyst": {
        "description": "Analyze defect patterns and recommend process corrections.",
        "skills": [AgentSkill(id="analyze", name="Analyze Pattern", description="Identify recurring failure modes")],
    },
    "planner": {
        "description": "Create rework and inspection work orders.",
        "skills": [AgentSkill(id="plan", name="Create Work Order", description="Open the rework or inspection order")],
    },
}
```

```python
lookup_lot(lot_id)                   # MES read model
search_process_specs(query)          # engineering spec knowledge base
create_work_order(title, priority)   # MES write model
```

Platform notes:

- **Plant-edge deployment:** the validated CPU profile runs on a single
  Xeon node, which fits edge/factory data halls where GPUs are rare.
- Keep tool calls against MES read models; write models (work orders)
  should pass through the same guardrails as user-facing text.

## Government and public sector

A citizen-services workflow processes applications: verify, review
against policy, action.

```python
AGENT_CONFIGS = {
    "applications_officer": {
        "description": "Verify submitted applications and assemble the case file.",
        "skills": [AgentSkill(id="verify", name="Verify Application", description="Check completeness and assemble the case")],
    },
    "policy_reviewer": {
        "description": "Review cases against eligibility policy.",
        "skills": [AgentSkill(id="review", name="Review Policy", description="Match the case to eligibility rules")],
    },
    "registry_actioner": {
        "description": "Record decisions and dispatch notifications.",
        "skills": [AgentSkill(id="record", name="Record Decision", description="Write the decision and notify the applicant")],
    },
}
```

```python
lookup_application(application_id)   # case-file read model
search_policy(query)                 # legislation/policy knowledge base
create_decision_record(title, decision)
```

Platform notes:

- **Sovereignty and confidentiality are table stakes.** Data-residency
  obligations map directly onto the validated TDX confidential-agent
  path: decision processing runs inside hardware-isolated TDs on
  domestically-controlled Xeon hosts.
- Prefer a fully on-prem stack (the validated OpenShift + in-cluster
  model serving path) over external MaaS endpoints.

## Retail and e-commerce

A customer-operations workflow handles escalations: gather order
history, recommend resolution, issue the credit.

```python
AGENT_CONFIGS = {
    "order_investigator": {
        "description": "Gather order, shipment, and return history for escalations.",
        "skills": [AgentSkill(id="gather", name="Gather History", description="Assemble the order and return timeline")],
    },
    "resolution_advisor": {
        "description": "Recommend resolution within policy limits.",
        "skills": [AgentSkill(id="recommend", name="Recommend Resolution", description="Propose refund, replacement, or escalation")],
    },
    "credits_actioner": {
        "description": "Issue credits and create return authorizations.",
        "skills": [AgentSkill(id="issue", name="Issue Credit", description="Apply the approved resolution")],
    },
}
```

```python
lookup_order(order_id)               # commerce read model
search_returns_policy(query)         # policy knowledge base
create_return_authorization(title, order_id)
```

Platform notes:

- **Peak-event economics:** seasonal traffic spikes make the validated
  multi-model routing (small tier for "where is my order?", large tier
  for dispute analysis) the headline feature.
- PCI scope: keep card data out of the agentic path entirely -- tools
  reference order IDs, never PANs, so the workflow stays outside CDE.

---

## Choosing platform features by vertical

| Vertical | Guardrails (TrustyAI upgrade) | TDX confidential VMs | On-prem CPU serving | Audit (MLflow upgrade) |
| --- | --- | --- | --- | --- |
| Healthcare provider | Required for PHI | Strong default | Common | Required |
| Banking and securities | Required | For data sovereignty | Common | Required |
| Telecommunications | Standard | Optional | Strong fit (NOC edge) | Standard |
| Manufacturing | Standard | Optional | Strong fit (plant edge) | Standard |
| Government | Required | Strong default (sovereignty) | Strong default | Required |
| Retail | Standard | Optional | Optional | Standard |

"Required" marks the feature the compliance regime will demand; "strong
default" marks where the validated platform gives a decisive advantage.
All four columns are blueprint upgrade paths already documented in the
[README's alignment table](../README.md#blueprint-alignment) -- vertical
selection decides priority, not implementation.

## The rule that keeps this cheap

Every vertical above changes **only** the three customization files. The
90-test suite, the CI gates, the claim registry, and every platform
validation in the README (CPU profile, AMX, NUMA, TDX, Gaudi, kagenti
enrollment) apply unchanged, because none of them know what the agents
are called. Swap the personas, keep the contracts -- that is the whole
point of the transport-agnostic design.
