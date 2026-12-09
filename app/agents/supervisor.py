"""CrossExam's workflow supervisor and A2A client for specialist work."""

from __future__ import annotations

import json
from typing import Literal

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import HumanMessage

from app.agents import agents, prompts
from app.agents.a2a import delegate
from app.agents.context import AgentContext
from app.agents.llm import get_chat_model
from app.agents.middleware.stack import build_middleware
from app.agents.tools.read_tools import match_engine, pack_overview
from app.config import settings
from app.rules.match_engine import MatchResult
from app.schemas import (
    SCHEMA_BY_TYPE,
    Classification,
    DocType,
    ExceptionFinding,
    ReconciliationReport,
    SupervisorDecision,
)

Stage = Literal["classify", "extract", "investigate", "resume"]


def enqueue(stage: Stage, entity_id: str, priority: str, *, resume: dict | None = None) -> None:
    """Route scheduled work to its Celery executor."""
    from app.workers import tasks
    from app.workers.celery_app import queue_for

    executor = {
        "classify": tasks.classify_document,
        "extract": tasks.extract_document,
        "investigate": tasks.investigate_pack,
        "resume": tasks.resume_pack,
    }[stage]
    args = (entity_id, resume) if stage == "resume" else (entity_id,)
    executor.apply_async(args, queue=queue_for("agent", priority))


def dispatch_extraction(document_ids: list[str], priority: str) -> None:
    for document_id in document_ids:
        enqueue("extract", document_id, priority)


def dispatch_pack_followup(pack_id: str, route: str) -> None:
    if route == "investigate":
        from app.services.pipeline import priority_of_pack

        enqueue("investigate", pack_id, priority_of_pack(pack_id).value)


def classify(page_texts: list[str], filename: str, ctx: AgentContext) -> Classification:
    if settings.a2a_url:
        output = delegate("classify", ctx, payload={"page_texts": page_texts, "filename": filename})
        return Classification.model_validate(output)
    return agents.classify_local(page_texts, filename, ctx)


def extract(doc_type: str, text: str, filename: str, ctx: AgentContext, tier: str = "small",
            feedback: list[str] | None = None) -> tuple[dict, float, str]:
    schema = SCHEMA_BY_TYPE[DocType(doc_type)]
    if settings.a2a_url:
        output = delegate("extract", ctx, payload={
            "doc_type": doc_type, "text": text, "filename": filename, "tier": tier, "feedback": feedback,
        })
        data = schema.model_validate(output["data"]).model_dump(mode="json")
        return data, float(data["confidence"]), output["model"]
    return agents.extract_local(doc_type, text, filename, ctx, tier, feedback)


def deterministic_pack_route(result: MatchResult) -> str | None:
    if result.route == "wait" or (result.route == "auto_approve" and not settings.supervisor_for_clean_packs):
        return result.route
    return None


def review_pack(ctx: AgentContext) -> SupervisorDecision:
    model = create_agent(
        get_chat_model("small"), tools=[run_reconciler, pack_overview, match_engine],
        system_prompt=prompts.SUPERVISOR, middleware=build_middleware(kind="supervisor"),
        response_format=ToolStrategy(SupervisorDecision), context_schema=AgentContext, name="supervisor",
    )
    result = model.invoke(
        {"messages": [HumanMessage("Decide where this shipment pack goes next.")]}, context=ctx,
        config=ctx.run_config())
    return result["structured_response"]


def validated_pack_route(result: MatchResult, decision: SupervisorDecision, ctx: AgentContext) -> str:
    if "possible_injection" in ctx.flags or decision.route == "human_review":
        return "human_review"
    if result.route == "auto_approve" and decision.route != "auto_approve":
        return "investigate"
    return result.route


@tool
def run_reconciler(runtime: ToolRuntime[AgentContext]) -> str:
    """Ask the reconciliation specialist to propose links for stray papers and run the match engine."""
    from app.services.pipeline import link_documents

    ctx = runtime.context
    if settings.a2a_url:
        report = ReconciliationReport.model_validate(delegate("reconcile", ctx, request_id=runtime.tool_call_id))
    else:
        report = agents.reconcile_local(ctx)
    linked = link_documents(ctx.pack_id, report.linked_document_ids)
    return json.dumps({**report.model_dump(), "linked_document_ids": linked})


def investigate(ctx: AgentContext, thread_id: str, resume: dict | None = None) -> dict:
    if settings.a2a_url:
        outcome = delegate("investigate", ctx, thread_id=thread_id, resume=resume)
        if outcome.get("finding") is not None:
            outcome["finding"] = ExceptionFinding.model_validate(outcome["finding"])
        return outcome
    return agents.run_exception_local(ctx, thread_id, {"decisions": resume["decisions"]} if resume is not None else None)
