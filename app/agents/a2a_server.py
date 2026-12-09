"""Internal HTTP+JSON endpoints for CrossExam's specialist agents."""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from app.agents import agents
from app.agents.a2a import COMPLETED, INPUT_REQUIRED, MEDIA_TYPE, SKILLS, stable_id
from app.agents.context import AgentContext
from app.config import settings
from app.db.models import AgentResume, AgentTask, ShipmentPack
from app.db.session import session_scope
from app.observability.logging import configure_logging
from app.observability.metrics import setup_metrics
from app.observability.tracing import setup_tracing

Skill = Literal["classify", "extract", "reconcile", "investigate"]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    setup_metrics()
    yield


app = FastAPI(title="CrossExam specialist agents", lifespan=lifespan)
setup_tracing(fastapi_app=app)


class Work(BaseModel):
    context: AgentContext
    input: dict
    thread_id: str | None = None
    resume: dict | None = None


class DataPart(BaseModel):
    data: Work


class Message(BaseModel):
    role: Literal["ROLE_USER"]
    messageId: str
    parts: list[DataPart]
    taskId: str | None = None
    contextId: str | None = None


class SendMessage(BaseModel):
    message: Message


def authorize(authorization: str = Header(default=""), a2a_version: str = Header(default="1.0")) -> None:
    if settings.a2a_token and not secrets.compare_digest(
        authorization.encode(), f"Bearer {settings.a2a_token}".encode()
    ):
        raise HTTPException(401, "Invalid specialist service credentials", headers={"WWW-Authenticate": "Bearer"})
    if a2a_version != "1.0":
        raise HTTPException(400, "Supported A2A version: 1.0")


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/{skill}/.well-known/agent-card.json")
def agent_card(skill: Skill, request: Request):
    card = {
        "name": f"CrossExam {skill}",
        "description": SKILLS[skill],
        "version": "1.0.0",
        "supportedInterfaces": [{
            "url": f"{request.base_url}{skill}", "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0",
        }],
        "capabilities": {},
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [{"id": skill, "name": skill, "description": SKILLS[skill], "tags": ["supply-chain"]}],
    }
    if settings.a2a_token:
        card.update(securitySchemes={"internal": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
                    securityRequirements=[{"schemes": {"internal": {"list": []}}}])
    return card


def run_specialist(skill: Skill, work: Work) -> dict:
    ctx, args = work.context, work.input
    if skill == "classify":
        return agents.classify_local(ctx=ctx, **args).model_dump(mode="json")
    if skill == "extract":
        data, confidence, model = agents.extract_local(ctx=ctx, **args)
        return {"data": data, "confidence": confidence, "model": model}
    if skill == "reconcile":
        return agents.reconcile_local(ctx).model_dump(mode="json")
    outcome = agents.run_exception_local(
        ctx, work.thread_id, {"decisions": work.resume["decisions"]} if work.resume is not None else None,
    )
    if outcome.get("finding") is not None:
        outcome["finding"] = outcome["finding"].model_dump(mode="json")
    return outcome


@app.post("/{skill}/message:send", dependencies=[Depends(authorize)])
def send_message(skill: Skill, request: SendMessage):
    msg = request.message
    if len(msg.parts) != 1:
        raise HTTPException(400, "Expected one work data part")
    work = msg.parts[0].data
    if skill == "investigate" and not work.thread_id:
        raise HTTPException(400, "Missing investigation thread")
    task_id = (
        stable_id(f"investigate:{work.thread_id}")
        if skill == "investigate" else stable_id(f"{skill}:{msg.messageId}")
    )
    if work.resume is not None:
        if skill != "investigate" or msg.taskId != task_id or msg.contextId != task_id:
            raise HTTPException(400, "Resume must reference the investigation task and context")
    elif msg.taskId or msg.contextId:
        raise HTTPException(400, "Only investigation resumes accept task and context IDs")

    with session_scope() as session:
        # Serialize duplicate requests across HTTP processes, including first delivery.
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(task_id, 0))))
        task = session.get(AgentTask, task_id)
        if task and msg.messageId in task.replies:
            return JSONResponse({"task": task.replies[msg.messageId]}, media_type=MEDIA_TYPE)
        if work.resume is not None:
            approved = session.get(AgentResume, work.context.pack_id)
            if approved is None or approved.payload != work.resume:
                raise HTTPException(403, "Resume requires a decision recorded by the review API")
            if task is None:
                # A review already open when A2A is enabled has a LangGraph thread
                # and a saved decision, but has never had an A2A task.
                pack = session.get(ShipmentPack, work.context.pack_id)
                if not pack or pack.agent_thread_id != work.thread_id or not pack.agent_thread_id:
                    raise HTTPException(404, "Investigation task not found")
                checkpoint = agents.build_exception_agent().get_state(
                    {"configurable": {"thread_id": work.thread_id}},
                )
                if not any(step.interrupts for step in checkpoint.tasks):
                    raise HTTPException(409, "Investigation has no pending review")
            elif task.state["status"]["state"] != INPUT_REQUIRED:
                raise HTTPException(409, "Task is not waiting for a decision")
        if task and work.resume is None:
            return JSONResponse({"task": task.state}, media_type=MEDIA_TYPE)

        output = run_specialist(skill, work)
        state = {
            "id": task_id,
            "contextId": task_id,
            "status": {"state": INPUT_REQUIRED if "interrupt" in output else COMPLETED},
            "artifacts": [{
                "artifactId": msg.messageId,
                "parts": [{"data": {"output": output, "flags": work.context.flags, "notes": work.context.notes}}],
            }],
        }
        if task is None:
            session.add(AgentTask(id=task_id, skill=skill, state=state, replies={msg.messageId: state}))
        else:
            task.state = state
            task.replies = {**task.replies, msg.messageId: state}
    return JSONResponse({"task": state}, media_type=MEDIA_TYPE)


@app.get("/{skill}/tasks/{task_id}", dependencies=[Depends(authorize)])
def get_task(skill: Skill, task_id: str):
    with session_scope() as session:
        task = session.get(AgentTask, task_id)
        if task is None or task.skill != skill:
            raise HTTPException(404, "Task not found")
        return JSONResponse(task.state, media_type=MEDIA_TYPE)
