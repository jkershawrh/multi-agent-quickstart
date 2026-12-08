"""Multi-Agent Orchestrator -- discovers and delegates to A2A agents.

Discovers agents via HTTP GET to /.well-known/agent-card.json,
maintains a registry, and executes multi-step workflows by
delegating tasks to agents via the A2A JSON-RPC protocol.

Domain-agnostic: configure agent names, skills, and workflows
via environment variables. Ships with 3 example agents
(research, analyst, executor) that work in demo mode.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import time
import uuid
import zipfile
from contextlib import asynccontextmanager

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse

import models
from approval_store import ApprovalStore
from auth import AGENT_AUTH_TOKEN, TokenAuthMiddleware
from workflow_policy import load_policy

try:
    import grpc

    import classify_pb2
    import classify_pb2_grpc
    GRPC_AVAILABLE = True
except ImportError:
    GRPC_AVAILABLE = False

def _parse_otlp_headers(raw):
    """Parse OTEL_EXPORTER_OTLP_TRACES_HEADERS style "k1=v1,k2=v2" into a dict.

    Empty/None returns None (no headers). Malformed entries are skipped.
    """
    if not raw:
        return None
    pairs = [p.split("=", 1) for p in raw.split(",") if "=" in p]
    return {k.strip(): v.strip() for k, v in pairs} if pairs else None


try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        ConsoleSpanExporter,
        SimpleSpanProcessor,
    )
    _otel_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    # Optional OTLP headers ("k1=v1,k2=v2"), e.g. multi-tenant Tempo
    # tenancy: x-scope-orgid=<tenant id>. Parsed per the OTEL_EXPORTER_OTLP_HEADERS
    # convention so standard tooling keeps working.
    _otel_headers_raw = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")
    # Optional explicit protocol override: "grpc" (default) or "http".
    _otel_protocol = os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc").lower()
    _provider = TracerProvider()
    if _otel_endpoint:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter,
        )
        _exporter_kwargs = {"endpoint": _otel_endpoint}
        _parsed_headers = _parse_otlp_headers(_otel_headers_raw)
        if _parsed_headers:
            _exporter_kwargs["headers"] = _parsed_headers
        # Transport follows the endpoint: HTTP collector endpoints (Tempo
        # distributors commonly expose OTLP/HTTP on 4318; gRPC on 4317 is
        # often TLS-only in managed TempoStacks) use the HTTP exporter.
        if ":4318/" in _otel_endpoint or _otel_protocol == "http":
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter as OTLPHTTPSpanExporter,
            )
            _exporter = OTLPHTTPSpanExporter(**_exporter_kwargs)
        else:
            _exporter = OTLPSpanExporter(**_exporter_kwargs)
        _provider.add_span_processor(SimpleSpanProcessor(_exporter))
    else:
        _provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(_provider)
    OTEL_AVAILABLE = True
except ImportError:
    OTEL_AVAILABLE = False

# ----------------------------------------------------------------------------
# MLflow experiment tracking -- the blueprint's audit-trail surface.
# OTel spans fire for operational observability (latency, bottlenecks);
# MLflow runs record what the agent *decided* (query, routing, model,
# per-step results) for data-science and compliance review.
# ----------------------------------------------------------------------------
try:
    import mlflow
    _mlflow_uri = os.environ.get("MLFLOW_TRACKING_URI", "")
    MLFLOW_AVAILABLE = bool(_mlflow_uri)
    if MLFLOW_AVAILABLE:
        mlflow.set_tracking_uri(_mlflow_uri)
        _mlflow_exp = os.environ.get("MLFLOW_EXPERIMENT_NAME", "multi-agent-quickstart")
        mlflow.set_experiment(_mlflow_exp)
except ImportError:
    MLFLOW_AVAILABLE = False


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("orchestrator")
if MLFLOW_AVAILABLE:
    logger.info("MLflow tracking: %s (experiment: %s)", _mlflow_uri, _mlflow_exp)
else:
    logger.info("MLflow tracking disabled (no tracking URI or mlflow not installed)")

if OTEL_AVAILABLE:
    tracer = trace.get_tracer("orchestrator")
else:
    tracer = None

AI_DISCLAIMER = (
    "Agent responses are AI-generated -- verify "
    "recommendations with qualified professionals."
)

# Agent URLs to discover on startup (comma-separated)
AGENT_URLS = os.environ.get(
    "AGENT_URLS",
    "http://research-agent:8001,http://analyst-agent:8002,http://executor-agent:8003",
)

SEMANTIC_ROUTER_ENDPOINT = os.environ.get("SEMANTIC_ROUTER_ENDPOINT", "")

# Public URL advertised in this service's own A2A agent card. Defaults to
# localhost for the local track; set to the in-cluster/route URL in deploys.
ORCHESTRATOR_PUBLIC_URL = os.environ.get("ORCHESTRATOR_PUBLIC_URL", "http://localhost:8000")

MODEL_ENDPOINT = os.environ.get("MODEL_ENDPOINT", "")
MODEL_ENDPOINT_SIMPLE = os.environ.get("MODEL_ENDPOINT_SIMPLE", MODEL_ENDPOINT)
MODEL_ENDPOINT_COMPLEX = os.environ.get("MODEL_ENDPOINT_COMPLEX", MODEL_ENDPOINT)
MODEL_NAME = os.environ.get("MODEL_NAME", "qwen2.5:1.5b")
MODEL_SIMPLE = os.environ.get("MODEL_SIMPLE", "qwen2.5:0.5b")
MODEL_COMPLEX = os.environ.get("MODEL_COMPLEX", "qwen2.5:1.5b")
# Model used by the LLM-fallback classifier. Defaults to the complex tier:
# sub-1B simple-tier models (qwen2.5:0.5b) cannot follow the classification
# instruction and label almost every query COMPLEX, which silently disables
# routing. Override MODEL_CLASSIFY / MODEL_ENDPOINT_CLASSIFY to point at a
# dedicated classifier; llm-d-sc is the production answer for low-cost
# classification.
MODEL_CLASSIFY = os.environ.get("MODEL_CLASSIFY", "") or MODEL_COMPLEX
MODEL_ENDPOINT_CLASSIFY = os.environ.get("MODEL_ENDPOINT_CLASSIFY", "") or MODEL_ENDPOINT_COMPLEX

# Per-agent request timeout. Must exceed the agent's own LLM timeout
# (AGENT_LLM_TIMEOUT, default 60s) so slow CPU generations are not cut
# off mid-flight and reported as errors. Configurable for larger models.
A2A_CLIENT_TIMEOUT = float(os.environ.get("A2A_CLIENT_TIMEOUT", "120"))
AGENT_DISCOVERY_INTERVAL = float(os.environ.get("AGENT_DISCOVERY_INTERVAL", "10"))


# ---------------------------------------------------------------------------
# A2A Client
# ---------------------------------------------------------------------------


class A2AClient:
    """Discovers and communicates with A2A-compliant agents."""

    def __init__(self):
        self.agents: dict[str, models.DiscoveredAgent] = {}

    def _auth_headers(self) -> dict:
        if AGENT_AUTH_TOKEN:
            return {"Authorization": f"Bearer {AGENT_AUTH_TOKEN}"}
        return {}

    async def discover(self, base_url: str) -> models.DiscoveredAgent | None:
        """Fetch /.well-known/agent-card.json and register the agent."""
        url = f"{base_url.rstrip('/')}/.well-known/agent-card.json"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                card_data = resp.json()

            skills = [
                models.AgentSkill(**s)
                for s in card_data.get("skills", [])
            ]
            agent = models.DiscoveredAgent(
                name=card_data.get("name", "unknown"),
                url=base_url.rstrip("/"),
                status="active",
                skills=skills,
            )
            self.agents[agent.name] = agent
            logger.info("Discovered agent: %s at %s (%d skills)",
                        agent.name, base_url, len(skills))
            return agent
        except Exception as e:
            logger.warning("Discovery failed for %s: %s", base_url, e)
            return None

    async def send_task(
        self, agent_name: str, text: str, model_override: str = "",
        endpoint_override: str = "", governance: dict | None = None,
    ) -> dict:
        """Send a tasks/send JSON-RPC request to a discovered agent."""
        agent = self.agents.get(agent_name)
        if not agent:
            return {"error": f"Agent not found: {agent_name}"}

        task_id = str(uuid.uuid4())
        params: dict = {
            "id": task_id,
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "user",
                "parts": [{"kind": "text", "text": text}],
            },
        }
        if model_override:
            params["model_override"] = model_override
        if endpoint_override:
            params["endpoint_override"] = endpoint_override
        if governance:
            params["governance"] = governance

        rpc_request = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tasks/send",
            "params": params,
        }

        try:
            async with httpx.AsyncClient(timeout=A2A_CLIENT_TIMEOUT) as client:
                resp = await client.post(
                    f"{agent.url}/a2a",
                    json=rpc_request,
                    headers=self._auth_headers(),
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            logger.error("Task send to %s failed: %s", agent_name, e)
            return {"error": str(e)}

    def list_agents(self) -> list[models.DiscoveredAgent]:
        return list(self.agents.values())

    def get_agent(self, name: str) -> models.DiscoveredAgent | None:
        return self.agents.get(name)


# ---------------------------------------------------------------------------
# Semantic Router (llm-d-sc integration)
# ---------------------------------------------------------------------------

COMPLEXITY_TO_WORKFLOW = {
    "SIMPLE": "lightweight",
    "MEDIUM": "standard",
    "COMPLEX": "comprehensive",
    "REASONING": "comprehensive",
}

COMPLEXITY_TO_MODEL = {
    "SIMPLE": "simple",
    "MEDIUM": "simple",
    "COMPLEX": "complex",
    "REASONING": "complex",
}


LLM_CLASSIFY_PROMPT = (
    "Classify the following query's complexity into exactly one label: "
    "SIMPLE, MEDIUM, COMPLEX, or REASONING.\n\n"
    "SIMPLE = single fact lookup, status check, or straightforward action.\n"
    "MEDIUM = requires some analysis or a multi-step procedure.\n"
    "COMPLEX = requires deep investigation, synthesis across domains, or architecture.\n"
    "REASONING = requires formal reasoning, proofs, or multi-step logical deduction.\n\n"
    "Reply with ONLY the label, nothing else.\n\nQuery: {query}"
)

VALID_LABELS = {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}


class SemanticRouter:
    """Classifies queries via llm-d-sc gRPC or LLM fallback."""

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.channel = None
        self.stub = None
        self.mode = "inactive"

    async def connect(self):
        if self.endpoint and GRPC_AVAILABLE:
            try:
                self.channel = grpc.aio.insecure_channel(self.endpoint)
                self.stub = classify_pb2_grpc.ClassifyStub(self.channel)
                self.mode = "llm-d-sc"
                logger.info("Semantic router connected (llm-d-sc): %s", self.endpoint)
                return
            except Exception as e:
                logger.warning("llm-d-sc connection failed: %s", e)

        if MODEL_ENDPOINT:
            self.mode = "llm-fallback"
            logger.info("Semantic router using LLM fallback via %s", MODEL_ENDPOINT)
        else:
            self.mode = "inactive"
            logger.info("Semantic routing disabled (no llm-d-sc or LLM endpoint)")

    @property
    def active(self) -> bool:
        return self.mode != "inactive"

    async def classify(self, text: str) -> models.ClassificationResult | None:
        if self.mode == "llm-d-sc" and self.stub:
            return await self._classify_grpc(text)
        elif self.mode == "llm-fallback":
            return await self._classify_llm(text)
        return None

    async def _classify_grpc(self, text: str) -> models.ClassificationResult | None:
        start = time.monotonic()
        try:
            request = classify_pb2.ClassifyRequest(
                request_id=str(uuid.uuid4()),
                context=text,
            )
            response = await self.stub.Classify(request, timeout=5.0)
            latency_ms = round((time.monotonic() - start) * 1000, 2)

            if response.status != classify_pb2.OK:
                logger.warning("llm-d-sc returned status %s, falling back", response.status)
                return await self._classify_llm(text)

            signals = [
                models.ClassificationSignal(label=s.label, score=round(s.score, 4))
                for s in response.ranked
            ]
            top_label = signals[0].label if signals else "COMPLEX"
            selected = COMPLEXITY_TO_WORKFLOW.get(top_label, "comprehensive")
            model_tier = COMPLEXITY_TO_MODEL.get(top_label, "complex")

            return models.ClassificationResult(
                classifier_id=response.classifier_id,
                status="ok",
                signals=signals,
                selected_workflow=selected,
                selected_model=model_tier,
                latency_ms=latency_ms,
            )
        except Exception as e:
            logger.warning("llm-d-sc classify failed (%s), trying LLM fallback", e)
            return await self._classify_llm(text)

    async def _classify_llm(self, text: str) -> models.ClassificationResult | None:
        if not MODEL_ENDPOINT:
            return None
        # Classify with MODEL_CLASSIFY (complex tier by default). The
        # classifier must actually be able to follow the label instruction:
        # pointing it at a sub-1B model makes every query COMPLEX and
        # defeats the routing this component exists to provide. See the
        # MODEL_CLASSIFY note at the top of this file.
        classify_endpoint = MODEL_ENDPOINT_CLASSIFY or MODEL_ENDPOINT
        classify_model = MODEL_CLASSIFY or MODEL_NAME
        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{classify_endpoint}/chat/completions",
                    json={
                        "model": classify_model,
                        "messages": [
                            {"role": "user", "content": LLM_CLASSIFY_PROMPT.format(query=text[:500])},
                        ],
                        "temperature": 0,
                        "max_tokens": 10,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
            raw = data["choices"][0]["message"]["content"].strip().upper()
            label = raw.split()[0].strip(".,!") if raw else "COMPLEX"
            if label not in VALID_LABELS:
                label = "COMPLEX"
            latency_ms = round((time.monotonic() - start) * 1000, 2)

            selected = COMPLEXITY_TO_WORKFLOW.get(label, "comprehensive")
            model_tier = COMPLEXITY_TO_MODEL.get(label, "complex")

            return models.ClassificationResult(
                classifier_id="llm-fallback",
                status="ok",
                signals=[models.ClassificationSignal(label=label, score=1.0)],
                selected_workflow=selected,
                selected_model=model_tier,
                latency_ms=latency_ms,
            )
        except Exception as e:
            logger.warning("LLM classification failed: %s", e)
            return None

    async def close(self):
        if self.channel:
            await self.channel.close()


# ---------------------------------------------------------------------------
# Workflow engine
# ---------------------------------------------------------------------------

WORKFLOW_DEFINITIONS = {
    "lightweight": [
        ("executor", "execute"),
    ],
    "standard": [
        ("research", "investigate"),
        ("executor", "execute"),
    ],
    "comprehensive": [
        ("research", "investigate"),
        ("analyst", "analyze"),
        ("executor", "execute"),
    ],
    "general": [
        ("research", "investigate"),
        ("analyst", "recommend"),
        ("executor", "report"),
    ],
}


def _requests_task_creation(text: str) -> bool:
    return bool(re.search(r"\bcreate\s+(?:an?\s+)?(?:[a-z-]+\s+){0,3}task\b", text.lower()))


async def execute_workflow(
    a2a_client: A2AClient,
    query: str,
    workflow_type: str = "auto",
) -> models.WorkflowResponse:
    """Execute a multi-agent workflow by delegating tasks sequentially."""
    return await _execute_workflow_inner(a2a_client, query, workflow_type)


async def _execute_workflow_inner(
    a2a_client: A2AClient,
    query: str,
    workflow_type: str,
) -> models.WorkflowResponse:
    policy = load_policy()
    workflow_id = str(uuid.uuid4())
    classification = None
    model_override = ""
    endpoint_override = ""

    _wf_span = tracer.start_span("workflow", attributes={"workflow.type_requested": workflow_type}) if tracer else None
    try:
        if workflow_type == "auto" and semantic_router.active:
            _cls_span = tracer.start_span("classify", attributes={"classify.mode": semantic_router.mode}) if tracer else None
            try:
                classification = await semantic_router.classify(query)
            finally:
                if _cls_span:
                    if classification:
                        _cls_span.set_attribute("classify.result", classification.selected_workflow)
                        _cls_span.set_attribute("classify.top_label", classification.signals[0].label if classification.signals else "")
                        _cls_span.set_attribute("classify.latency_ms", classification.latency_ms)
                    _cls_span.end()

            if classification:
                workflow_type = classification.selected_workflow
                model_tier = classification.selected_model
                if model_tier == "simple":
                    model_override = MODEL_SIMPLE
                    endpoint_override = MODEL_ENDPOINT_SIMPLE
                else:
                    model_override = MODEL_COMPLEX
                    endpoint_override = MODEL_ENDPOINT_COMPLEX
                logger.info(
                    "Semantic routing: %s -> %s, model=%s (top signal: %s %.3f)",
                    workflow_type,
                    classification.selected_workflow,
                    model_override,
                    classification.signals[0].label if classification.signals else "?",
                    classification.signals[0].score if classification.signals else 0,
                )
            else:
                workflow_type = "comprehensive"
        elif workflow_type == "auto":
            workflow_type = "comprehensive"

        if _wf_span:
            _wf_span.set_attribute("workflow.type_resolved", workflow_type)
            _wf_span.set_attribute("workflow.model_override", model_override or "default")

        steps_config = WORKFLOW_DEFINITIONS.get(
            workflow_type,
            WORKFLOW_DEFINITIONS["comprehensive"],
        )

        steps: list[models.WorkflowStep] = []
        agents_involved: list[str] = []
        total_start = time.monotonic()

        context = query
        for agent_name, action in steps_config:
            step_start = time.monotonic()

            _agent_span = tracer.start_span("agent_call", attributes={
                "agent.name": agent_name,
                "agent.action": action,
            }) if tracer else None

            try:
                if (
                    agent_name == "executor"
                    and policy.requires_approval("executor", "create_task")
                    and _requests_task_creation(context)
                ):
                    approval = approval_store.create(
                        workflow_id, context, policy.reviewer_profile, policy.checksum
                    )
                    steps.append(models.WorkflowStep(
                        agent="executor", action=action,
                        result="Remediation paused: approval required before create_task.",
                        latency_ms=0,
                        policy_decisions=[{"tool": "create_task", "decision": "approval_required"}],
                    ))
                    agents_involved.append(agent_name)
                    total_latency = round((time.monotonic() - total_start) * 1000, 2)
                    response = models.WorkflowResponse(
                        workflow_id=workflow_id, status="pending_approval", steps=steps,
                        total_latency_ms=total_latency,
                        agents_involved=list(dict.fromkeys(agents_involved)),
                        classification=classification, policy=policy.public_dict(),
                        approval=ApprovalStore.public(approval), ai_disclaimer=AI_DISCLAIMER,
                    )
                    workflow_evidence[workflow_id] = response.model_dump()
                    return response
                task_text = f"[{action}] {context}"
                result = await a2a_client.send_task(
                    agent_name, task_text, model_override, endpoint_override,
                    governance={"allowed_tools": policy.allowed_tools(agent_name)},
                )
            finally:
                step_latency = round((time.monotonic() - step_start) * 1000, 2)
                if _agent_span:
                    _agent_span.set_attribute("agent.latency_ms", step_latency)
                    _agent_span.end()

            result_text = _extract_result_text(result)

            steps.append(models.WorkflowStep(
                agent=agent_name,
                action=action,
                result=result_text,
                latency_ms=step_latency,
            ))
            agents_involved.append(agent_name)
            context = f"{context}\n\nPrevious step ({agent_name}/{action}): {result_text}"

        total_latency = round((time.monotonic() - total_start) * 1000, 2)

        if _wf_span:
            _wf_span.set_attribute("workflow.total_latency_ms", total_latency)
            _wf_span.set_attribute("workflow.steps_count", len(steps))

        response = models.WorkflowResponse(
            workflow_id=workflow_id,
            steps=steps,
            total_latency_ms=total_latency,
            agents_involved=list(dict.fromkeys(agents_involved)),
            classification=classification, policy=policy.public_dict(),
            ai_disclaimer=AI_DISCLAIMER,
        )
        # MLflow audit trail: record what was asked, what was decided,
        # which model was used, and how long each step took. Run in a
        # background task so the audit trail never delays the API response.
        if MLFLOW_AVAILABLE:
            def _log_mlflow():
                try:
                    with mlflow.start_run(run_name=f"workflow:{query[:50]}") as run:
                        mlflow.log_params({
                            "query": query[:500],
                            "workflow_requested": workflow_type,
                            "workflow_resolved": workflow_type,
                            "agents": ",".join(dict.fromkeys(agents_involved)),
                            "steps_count": len(steps),
                        })
                        if classification:
                            mlflow.log_params({
                                "classification_label": classification.signals[0].label
                                    if classification.signals else "unknown",
                                "classification_latency_ms": classification.latency_ms,
                            })
                        mlflow.set_tags({
                            "model_override": model_override or "default",
                            "routing_mode": semantic_router.mode,
                            "framework": "multi-agent-quickstart",
                        })
                        mlflow.log_metrics({
                            "total_latency_ms": float(total_latency),
                            **{
                                f"step_{s.agent}_{s.action}_ms": float(s.latency_ms)
                                for s in steps
                            },
                        })
                        logger.info("MLflow run logged: %s", run.info.run_id)
                except Exception as e:
                    logger.warning("MLflow run logging failed: %s", e)

            import threading
            threading.Thread(target=_log_mlflow, daemon=True).start()

        workflow_evidence[workflow_id] = response.model_dump()
        if any("blocked by guardrails" in step.result.lower() for step in response.steps):
            global latest_guardrail_evidence
            latest_guardrail_evidence = response.model_dump()
        return response
    finally:
        if _wf_span:
            _wf_span.end()


def _extract_result_text(rpc_response: dict) -> str:
    """Extract text from A2A JSON-RPC response."""
    if rpc_response.get("error"):
        return f"Error: {rpc_response['error']}"

    result = rpc_response.get("result", {})
    artifacts = result.get("artifacts", [])
    if not artifacts:
        return "No result returned"

    texts = []
    for artifact in artifacts:
        for part in artifact.get("parts", []):
            if part.get("text"):
                texts.append(part["text"])

    return " ".join(texts) if texts else "No text in response"


def _sanitize_evidence(value):
    if isinstance(value, dict):
        return {key: _sanitize_evidence(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_evidence(item) for item in value]
    if not isinstance(value, str):
        return value
    sanitized = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[REDACTED]", value)
    sanitized = re.sub(r"\bBearer\s+\S+", "Bearer [REDACTED]", sanitized, flags=re.IGNORECASE)
    for env_name in ("MODEL_API_KEY", "AGENT_AUTH_TOKEN"):
        secret = os.environ.get(env_name, "")
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

a2a_client = A2AClient()
semantic_router = SemanticRouter(SEMANTIC_ROUTER_ENDPOINT)
approval_store = ApprovalStore()
workflow_evidence: dict[str, dict] = {}
latest_guardrail_evidence: dict = {"status": "not-captured"}


def _agent_urls() -> list[str]:
    return [u.strip().rstrip("/") for u in AGENT_URLS.split(",") if u.strip()]


async def _discover_missing_agents(urls: list[str]) -> int:
    registered_urls = {agent.url for agent in a2a_client.list_agents()}
    for url in urls:
        if url not in registered_urls:
            await a2a_client.discover(url)
    return len(a2a_client.list_agents())


async def _discovery_loop(urls: list[str]):
    """Keep discovering agents that were unavailable during startup."""
    while True:
        await asyncio.sleep(AGENT_DISCOVERY_INTERVAL)
        discovered = await _discover_missing_agents(urls)
        if discovered < len(urls):
            logger.warning("Agent registry incomplete: %d/%d registered", discovered, len(urls))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Discover agents and connect to semantic router on startup."""
    await semantic_router.connect()

    urls = _agent_urls()
    logger.info("Discovering %d agents...", len(urls))

    # Try discovery with retries for startup ordering
    for attempt in range(3):
        discovered = await _discover_missing_agents(urls)
        if discovered >= len(urls):
            break

        if attempt < 2:
            wait = 2 * (attempt + 1)
            logger.info(
                "Discovered %d/%d agents, retrying in %ds...",
                discovered, len(urls), wait,
            )
            await asyncio.sleep(wait)

    logger.info(
        "Agent discovery complete: %d agents registered",
        len(a2a_client.list_agents()),
    )
    discovery_task = asyncio.create_task(_discovery_loop(urls))
    try:
        yield
    finally:
        discovery_task.cancel()
        try:
            await discovery_task
        except asyncio.CancelledError:
            pass
        await semantic_router.close()


app = FastAPI(
    title="Multi-Agent Orchestrator",
    description=(
        "Domain-agnostic orchestrator that discovers and coordinates "
        "A2A-compliant agents with semantic routing, MCP tool calling, "
        "and inter-agent authentication. Runs on Intel Xeon CPU."
    ),
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(TokenAuthMiddleware)


@app.get("/health")
async def health():
    agents = a2a_client.list_agents()
    return {
        "status": "healthy",
        "agents_discovered": len(agents),
        "agent_names": [a.name for a in agents],
        "semantic_routing": semantic_router.mode,
        "tracing": "active" if OTEL_AVAILABLE else "inactive",
    }


@app.get("/ready")
async def ready(response: Response):
    """Report ready only after every configured agent is registered."""
    agents = a2a_client.list_agents()
    expected = len(_agent_urls())
    policy_valid = True
    policy_error = ""
    try:
        load_policy()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        policy_valid = False
        policy_error = str(exc)
    is_ready = len(agents) >= expected and policy_valid
    if not is_ready:
        response.status_code = 503
    return {
        "status": "ready" if is_ready else "not_ready",
        "agents_discovered": len(agents),
        "agents_expected": expected,
        "agent_names": [a.name for a in agents],
        "policy_valid": policy_valid,
        "policy_error": policy_error,
    }


@app.get("/.well-known/agent-card.json")
async def orchestrator_agent_card():
    """Serve the orchestrator's own A2A agent card."""
    card = models.AgentCard(
        name="orchestrator",
        description=(
            "Multi-agent orchestrator -- discovers and coordinates "
            "A2A-compliant agents with semantic routing. Runs on Intel Xeon CPU."
        ),
        url=ORCHESTRATOR_PUBLIC_URL,
        skills=[
            models.AgentSkill(
                id="orchestrate-workflow",
                name="Orchestrate Workflow",
                description="Execute a multi-agent workflow across discovered agents",
                tags=["orchestration", "workflow", "multi-agent"],
                examples=[
                    "Run a comprehensive workflow",
                    "Investigate and analyze this request",
                ],
            ),
        ],
    )
    return card.model_dump()


@app.get("/api/v1/agents")
async def list_agents():
    """List all discovered agents."""
    agents = a2a_client.list_agents()
    return {
        "agents": [a.model_dump() for a in agents],
        "count": len(agents),
    }


@app.get("/api/v1/policy")
async def get_policy():
    return load_policy().public_dict()


@app.get("/api/v1/approvals")
async def list_approvals():
    return {"approvals": approval_store.list_public()}


@app.post("/api/v1/approvals/{approval_id}/approve")
async def approve(approval_id: str):
    item, claimed = approval_store.claim_execution(approval_id)
    if not item:
        raise HTTPException(status_code=404, detail="approval not found")
    if not claimed:
        return ApprovalStore.public(item)
    result = await a2a_client.send_task(
        "executor", f"[execute] {item['query']}",
        governance={"allowed_tools": ["create_task"], "approved_tools": ["create_task"]},
    )
    decided = approval_store.complete(approval_id, _extract_result_text(result))
    if item["workflow_id"] in workflow_evidence:
        workflow_evidence[item["workflow_id"]]["status"] = "completed_after_approval"
        workflow_evidence[item["workflow_id"]]["approval"] = ApprovalStore.public(decided)
    return ApprovalStore.public(decided)


@app.post("/api/v1/approvals/{approval_id}/deny")
async def deny(approval_id: str):
    item = approval_store.get(approval_id)
    decided = approval_store.decide(approval_id, "denied")
    if not decided:
        raise HTTPException(status_code=404, detail="approval not found")
    if item and item["workflow_id"] in workflow_evidence:
        workflow_evidence[item["workflow_id"]]["status"] = "denied"
        workflow_evidence[item["workflow_id"]]["approval"] = ApprovalStore.public(decided)
    return ApprovalStore.public(decided)


@app.get("/api/v1/proof-pack/{workflow_id}")
async def proof_pack(workflow_id: str):
    evidence = workflow_evidence.get(workflow_id)
    if not evidence:
        raise HTTPException(status_code=404, detail="workflow not found")
    policy = load_policy()
    manifest = {
        "schema_version": "1.0.0", "workflow_id": workflow_id,
        "generated_at": int(time.time()), "policy_checksum": policy.checksum,
        "image_digest": os.environ.get("IMAGE_DIGEST", "unknown"),
        "source_commit": os.environ.get("SOURCE_COMMIT", "unknown"),
    }
    reviewer_profile = {
        "apiVersion": "agents.launchpad.redhat.com/v1alpha1",
        "kind": "ReviewerProfile", "metadata": {"name": policy.reviewer_profile},
        "spec": {"decisions": ["approve", "deny"], "tools": ["create_task"]},
    }
    agent_card = {
        "name": "executor", "description": "Executes approved remediation actions",
        "version": "0.1.0", "protocolVersion": "0.2.6",
        "skills": [{"id": "execute", "name": "Execute", "description": "Execute a governed action"}],
    }
    baseline = {
        "policy": "certified-baseline", "expected_status": "completed",
        "agents": ["research", "analyst", "executor"],
        "remediation": "create_task executes without approval",
    }
    files = {
        "manifest.json": json.dumps(manifest, indent=2),
        "baseline-workflow-summary.json": json.dumps(baseline, indent=2),
        "governed-workflow-summary.json": json.dumps(_sanitize_evidence(evidence), indent=2),
        "workflow-policy.json": json.dumps(policy.public_dict(), indent=2),
        "reviewer-profile.json": json.dumps(reviewer_profile, indent=2),
        "agent-card.json": json.dumps(agent_card, indent=2),
        "allowed-mcp-tools.json": json.dumps(policy.tools, indent=2),
        "routing-evidence.json": json.dumps(_sanitize_evidence(evidence.get("classification") or {}), indent=2),
        "agent-step-evidence.json": json.dumps(_sanitize_evidence(evidence.get("steps") or []), indent=2),
        "guardrail-denial-evidence.json": json.dumps(_sanitize_evidence(latest_guardrail_evidence), indent=2),
        "README.md": "Sanitized participant evidence. No runtime credentials are included.\n",
        "reproduce.md": "Apply the workflow policy, restart multi-agent, rerun the incident, approve create_task, then restore by deleting the ConfigMap.\n",
    }
    checksums = "".join(
        f"{hashlib.sha256(content.encode()).hexdigest()}  {name}\n"
        for name, content in sorted(files.items())
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        archive.writestr("checksums.sha256", checksums)
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="multi-agent-proof-{workflow_id}.zip"'
    })


@app.post("/api/v1/workflow")
async def run_workflow(request: models.WorkflowRequest):
    """Execute a multi-agent workflow."""
    return await execute_workflow(
        a2a_client,
        query=request.query,
        workflow_type=request.workflow_type,
    )


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
