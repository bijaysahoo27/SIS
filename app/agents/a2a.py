"""CrossExam's internal A2A 1.0 HTTP+JSON client."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import asdict
from functools import lru_cache
from uuid import NAMESPACE_URL, uuid5

import httpx
from opentelemetry.propagate import inject

from app.agents.context import AgentContext
from app.config import settings

COMPLETED = "TASK_STATE_COMPLETED"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
MEDIA_TYPE = "application/a2a+json"
SKILLS = {
    "classify": "Identify document types and page segments",
    "extract": "Extract structured fields from a document segment",
    "reconcile": "Reconcile a shipment pack and propose document links",
    "investigate": "Investigate a pack and propose actions for approval",
}


def stable_id(value: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"crossexam:a2a:{value}"))


@contextmanager
def specialist_client():
    headers = {"A2A-Version": "1.0", "Content-Type": MEDIA_TYPE}
    if settings.a2a_token:
        headers["Authorization"] = f"Bearer {settings.a2a_token}"
    inject(headers)
    with httpx.Client(base_url=settings.a2a_url.rstrip("/") + "/", headers=headers,
                      timeout=settings.a2a_timeout_seconds, trust_env=False) as client:
        yield client


@lru_cache(maxsize=32)
def specialist_endpoint(base_url: str, skill: str) -> str:
    """Discover the skill on its configured origin before sending any document data."""
    with specialist_client() as client:
        response = client.get(f"{skill}/.well-known/agent-card.json")
        response.raise_for_status()
        card = response.json()
    expected = f"{base_url.rstrip('/')}/{skill}"
    if not any(entry["id"] == skill for entry in card["skills"]):
        raise ValueError(f"Agent Card does not advertise {skill}")
    for interface in card["supportedInterfaces"]:
        if (interface["url"], interface["protocolBinding"], interface["protocolVersion"]) == (
            expected, "HTTP+JSON", "1.0",
        ):
            return expected
    raise ValueError(f"No configured A2A interface for {skill}")


def delegate(skill: str, ctx: AgentContext, *, payload: dict | None = None,
             thread_id: str | None = None, resume: dict | None = None, request_id: str | None = None) -> dict:
    data = {"context": asdict(ctx), "input": payload or {}}
    message = {"role": "ROLE_USER", "parts": [{"data": data}]}
    if thread_id:
        data["thread_id"] = thread_id
        if resume is not None:
            data["resume"] = resume
            message["taskId"] = stable_id(f"investigate:{thread_id}")
            message["contextId"] = message["taskId"]
        identity = json.dumps([thread_id, resume], sort_keys=True)
    else:
        identity = json.dumps([
            data, request_id, settings.prompt_version, settings.schema_version,
            settings.llm_provider, settings.model_small, settings.model_mid, settings.model_strong,
        ], sort_keys=True)
    message["messageId"] = stable_id(f"{skill}:{identity}")

    try:
        endpoint = specialist_endpoint(settings.a2a_url, skill)
        with specialist_client() as client:
            response = client.post(f"{endpoint}/message:send", json={"message": message})
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"A2A specialist timed out: {skill}") from exc
    except httpx.TransportError as exc:
        raise ConnectionError(f"A2A specialist unavailable: {skill}") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500:
            raise ConnectionError(f"A2A specialist failed: {skill}") from exc
        raise

    task = response.json()["task"]
    state = task["status"]["state"]
    if state not in (COMPLETED, INPUT_REQUIRED):
        raise ValueError(f"Unexpected A2A task state for {skill}: {state}")
    result = task["artifacts"][0]["parts"][0]["data"]
    for flag in result["flags"]:
        ctx.flag(flag)
    ctx.notes.extend(note for note in result["notes"] if note not in ctx.notes)
    return result["output"]
