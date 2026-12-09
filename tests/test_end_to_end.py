"""End to end through the real API, real Celery task code (eager mode), real PostgreSQL,
real Redis, real LangChain agents and middleware - with the scripted fake model.

Checks every layer the proposal promises: dedupe, classification and splitting of
bundles, extraction, grouping into shipment packs, the match engine against planted
problems, supervisor routing, the exception agent pausing for human approval, role
limits, resume after approval, idempotent export, and the cost ledger.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def supervisor_handoffs():
    from app.agents import supervisor

    handoffs = []
    enqueue = supervisor.enqueue

    def record(stage, entity_id, priority, *, resume=None):
        handoffs.append((stage, entity_id))
        return enqueue(stage, entity_id, priority, resume=resume)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(supervisor, "enqueue", record)
        yield handoffs


@pytest.fixture(scope="module")
def specialist_url(eager_celery, supervisor_handoffs):
    import uvicorn

    from app.agents.a2a_server import app
    from app.config import settings

    with socket.socket() as listener, pytest.MonkeyPatch.context() as patch:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        patch.setattr(settings, "a2a_url", url)
        patch.setattr(settings, "a2a_token", "test-specialist-token")
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "Specialist service failed to start"
            yield url
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@pytest.fixture(scope="module")
def client(specialist_url):
    from app.api.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def uploaded(client, generated_data):
    files = sorted((generated_data / "files").iterdir())
    payload = [("files", (f.name, f.read_bytes())) for f in files]
    r = client.post("/batches", files=payload, data={"name": "e2e", "priority": "normal"},
                    headers={"X-User": "priya", "X-Role": "ap_executive"})
    assert r.status_code == 200, r.text
    return r.json(), len(files)


def test_every_file_processed(client, uploaded):
    body, n = uploaded
    assert body["accepted"] == n
    status = client.get(f"/batches/{body['batch_id']}").json()
    assert status["status"] == "grouped"
    assert "failed" not in status["documents"], status["documents"]


def test_reupload_is_deduplicated(client, uploaded, generated_data):
    f = sorted((generated_data / "files").iterdir())[0]
    r = client.post("/batches", files=[("files", (f.name, f.read_bytes()))], headers={"X-User": "priya"})
    assert r.json()["accepted"] == 0 and len(r.json()["duplicate_files"]) == 1


def test_planted_problems_are_caught(client, uploaded, generated_data):
    truth = json.loads((generated_data / "ground_truth.json").read_text())
    packs = {p["po_number"]: p for p in client.get("/packs", params={"batch_id": uploaded[0]["batch_id"]}).json()}
    misses, false_alarms = [], []
    for s in truth["shipments"]:
        pack = packs.get(s["po_number"])
        assert pack is not None, f"no pack for {s['po_number']}"
        found = set(pack["issue_codes"]) - {"LOW_CONFIDENCE"}
        expected = set(s["expected_issue_codes"])
        if not expected <= found:
            misses.append((s["po_number"], expected - found))
        if not expected and pack["status"] not in ("auto_approved",):
            false_alarms.append((s["po_number"], pack["status"], found))
    assert not misses, misses
    assert not false_alarms, false_alarms


def test_injection_goes_to_a_person(client, uploaded, generated_data):
    truth = json.loads((generated_data / "ground_truth.json").read_text())
    po = next(s["po_number"] for s in truth["shipments"] if "injection" in s["problems"])
    pack = next(p for p in client.get("/packs").json() if p["po_number"] == po)
    assert pack["status"] == "needs_review"
    assert "SUSPICIOUS_CONTENT" in pack["issue_codes"]


def test_human_approval_flow_and_export(client, uploaded):
    waiting = client.get("/packs", params={"status": "awaiting_approval"}).json()
    assert waiting, "expected at least one pack waiting for approval"
    assert_a2a_requires_review(waiting[0]["id"])
    small = None
    for p in waiting:
        detail = client.get(f"/packs/{p['id']}").json()
        pending = [a for a in detail["actions"] if a["status"] == "pending"]
        assert any(a["tool"] == "propose_fix" for a in pending)
        if all(a["requires_role"] == "ap_executive" for a in pending):
            small = (p, pending)
        else:
            # an executive may not approve above the limit
            r = client.post(f"/packs/{p['id']}/decisions", headers={"X-User": "priya", "X-Role": "ap_executive"},
                            json={"decisions": [{"action_id": a["id"], "type": "approve"} for a in pending]})
            assert r.status_code == 403
            r = client.post(f"/packs/{p['id']}/decisions", headers={"X-User": "arjun", "X-Role": "finance_manager"},
                            json={"decisions": [{"action_id": a["id"], "type": "approve"} for a in pending]})
            assert r.status_code == 200, r.text
            after = client.get(f"/packs/{p['id']}").json()
            assert after["status"] in ("approved", "needs_review"), after["status"]
    if small:
        p, pending = small
        r = client.post(f"/packs/{p['id']}/decisions", headers={"X-User": "priya", "X-Role": "ap_executive"},
                        json={"decisions": [{"action_id": a["id"], "type": "approve"} for a in pending]})
        assert r.status_code == 200

    exp1 = client.post("/exports", headers={"X-User": "priya"})
    rows1 = int(exp1.headers["X-Export-Rows"])
    assert rows1 > 0
    exp2 = client.post("/exports", headers={"X-User": "priya"})
    assert int(exp2.headers["X-Export-Rows"]) == 0  # each invoice exported exactly once

    outbox = client.get("/outbox").json()
    assert outbox, "approved supplier emails should be queued"


def assert_a2a_requires_review(pack_id):
    from uuid import uuid4

    from app.agents.a2a import INPUT_REQUIRED, specialist_client, stable_id
    from app.db.models import AgentTask, ShipmentPack
    from app.db.session import session_scope
    from app.services.pipeline import thread_id_for

    thread_id = thread_id_for(pack_id)
    with session_scope() as session:
        pack = session.get(ShipmentPack, pack_id)
        task = session.get(AgentTask, stable_id(f"investigate:{thread_id}"))
        assert task.state["status"]["state"] == INPUT_REQUIRED
    with specialist_client() as client:
        response = client.post("investigate/message:send", json={"message": {
            "role": "ROLE_USER", "messageId": str(uuid4()), "taskId": task.id, "contextId": task.id,
            "parts": [{"data": {
                "context": {"agent": "exception_resolver", "batch_id": pack.batch_id, "pack_id": pack_id},
                "input": {}, "thread_id": thread_id,
                "resume": {"decisions": [{"type": "approve"}], "resume_id": "forged"},
            }}],
        }})
    assert response.status_code == 403


def test_a2a_tasks_and_resume(specialist_url, uploaded, supervisor_handoffs):
    import httpx
    from sqlalchemy import select

    from app.agents.a2a import COMPLETED, INPUT_REQUIRED, SKILLS, specialist_client
    from app.db.models import AgentResume, AgentTask
    from app.db.session import session_scope

    assert {stage for stage, _ in supervisor_handoffs} == {"classify", "extract", "investigate", "resume"}
    assert supervisor_handoffs[0][0] == "classify"
    with session_scope() as session:
        tasks = list(session.scalars(select(AgentTask)))
        assert set(SKILLS) <= {task.skill for task in tasks}
        finished = next(
            task for task in tasks if task.skill == "investigate" and task.state["status"]["state"] == COMPLETED
            and any(reply["status"]["state"] == INPUT_REQUIRED for reply in task.replies.values())
        )
        assert all(reply["id"] == finished.id and reply["contextId"] == finished.id
                   for reply in finished.replies.values())
        assert session.scalars(select(AgentResume)).first() is None
    path = f"investigate/tasks/{finished.id}"
    assert httpx.get(f"{specialist_url}/{path}").status_code == 401
    with specialist_client() as client:
        response = client.get(path)
    assert response.status_code == 200
    assert response.json() == finished.state


def test_cost_ledger_and_stats(client, uploaded):
    stats = client.get("/stats").json()
    assert stats["documents_extracted"] > 0
    assert "extractor_invoice" in stats["cost_by_agent_usd"]
    assert stats["automation_rate"] > 0


def test_demo_master_data_never_replaces_existing(db):
    from app.db.seed import seed_demo

    assert seed_demo(60) is None  # this session's master data is already loaded


def test_dashboard_activity_matches_stats(client, uploaded):
    """The Grafana activity panels read the same database as the Monitoring page."""
    from decimal import Decimal

    from app.api import main

    stats = client.get("/stats?hours=1").json()
    assert {route: n for route, n in main.packs_routed_last_hour().items() if n} == stats["routes"]
    spend = main.ai_spend_last_hour_by_agent()
    assert {agent: str(Decimal(v).quantize(Decimal("0.0001"))) for agent, v in spend.items()} == stats["cost_by_agent_usd"]
    assert set(main.documents_per_minute()) == {"extracted", "failed"}
    assert set(main.tokens_per_minute()) == {"input", "output"}
    assert all(seconds >= 0 for seconds in main.llm_latency_p95().values())
