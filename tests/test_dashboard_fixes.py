"""
tests/test_dashboard_fixes.py — Isolated Tests for Dashboard DB & Checkpointer Fixes
====================================================================================
Uses temporary SQLite databases and lightweight mocked graphs ONLY.
Never modifies database/tracker.db or executes live scraping/emails/applications.
"""

import sys
import time
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

import pytest
from langgraph.graph import StateGraph, START, END

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config as cfg
import dashboard.app as dash_app
from agent.graph import get_checkpointer
from database.db_manager import DatabaseManager


class _MiniState(TypedDict):
    run_id: str
    step_count: int
    applied_jobs: list
    emailed_jobs: list
    staged_approvals: list
    report_summary: dict


def _build_lightweight_graph(checkpointer):
    graph = StateGraph(_MiniState)

    def step_node(state: _MiniState):
        return {
            "step_count": state.get("step_count", 0) + 1,
            "applied_jobs": [],
            "emailed_jobs": [],
            "staged_approvals": [],
            "report_summary": {"metrics": {"applied": 0, "emailed": 0, "staged_approvals": 0}},
        }

    graph.add_node("step", step_node)
    graph.add_edge(START, "step")
    graph.add_edge("step", END)
    return graph.compile(checkpointer=checkpointer)


@pytest.fixture
def isolated_client(tmp_path):
    temp_db_path = str(tmp_path / "dash_test.db")
    temp_db = DatabaseManager(temp_db_path)

    dash_app.app.config["TESTING"] = True
    dash_app.app.config["WTF_CSRF_ENABLED"] = False
    dash_app.login_limiter.reset()
    dash_app.agent_run_limiter.reset()
    dash_app.agent_log_buffer.clear()
    with dash_app.agent_lock:
        dash_app.agent_running = False
        dash_app.current_thread_id = None

    with patch.object(cfg, "DB_PATH", temp_db_path), \
         patch.object(dash_app, "_DB_INSTANCE", temp_db), \
         patch.object(dash_app, "_DB_INSTANCE_PATH", temp_db_path):
        client = dash_app.app.test_client()
        with client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user"] = "TestUser"
        yield client, temp_db


def _wait_for_agent_idle(timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not dash_app.agent_running:
            return
        time.sleep(0.05)
    raise TimeoutError("Dashboard background agent thread did not finish in time.")


# ── Test 1: Application-Status Update with Valid DB ──────────────────────────


def test_application_status_update_valid_db(isolated_client):
    client, db = isolated_client
    job_url = "https://boards.greenhouse.io/acme/jobs/123456"
    job_hash = db.make_job_hash(job_url)
    assert db.add_job({
        "job_url": job_url,
        "title": "AI Engineer",
        "company": "Acme",
        "portal": "ats",
    })

    # Transition to 'applied' (previously raised UnboundLocalError for 'db')
    resp_applied = client.post(
        f"/api/applications/{job_hash}/status",
        json={"status": "applied", "notes": "Applied manually"},
    )
    assert resp_applied.status_code == 200
    assert resp_applied.get_json()["new_status"] == "applied"

    # Transition to 'interview'
    resp_int = client.post(
        f"/api/applications/{job_hash}/status",
        json={"status": "interview", "notes": "Round 1"},
    )
    assert resp_int.status_code == 200
    assert resp_int.get_json()["new_status"] == "interview"

    with db._get_conn() as conn:
        row = conn.execute(
            "SELECT status, notes FROM applications WHERE job_hash = ?",
            (job_hash,),
        ).fetchone()
        assert row["status"] == "interview"
        assert row["notes"] == "Round 1"

    # Invalid status -> 400
    resp_bad = client.post(
        f"/api/applications/{job_hash}/status",
        json={"status": "bogus_status"},
    )
    assert resp_bad.status_code == 400

    # Non-existent hash -> 404
    resp_404 = client.post(
        "/api/applications/nonexistent_hash_0000/status",
        json={"status": "rejected"},
    )
    assert resp_404.status_code == 404


# ── Test 2: Application-Status Update When DB Initialization Fails ───────────


def test_application_status_update_when_db_init_fails(isolated_client):
    client, _ = isolated_client
    with patch.object(dash_app, "get_db", side_effect=RuntimeError("DB initialization failed")):
        resp = client.post(
            "/api/applications/abc12345def67890/status",
            json={"status": "applied"},
        )
    assert resp.status_code == 500
    data = resp.get_json()
    assert data["status"] == "error"
    assert "UnboundLocalError" not in data["message"]
    assert "DB initialization failed" in data["message"]


# ── Tests 3, 4, 5: LangGraph Checkpointer Thread ID, Uniqueness & Resumption ─


def test_dashboard_agent_run_uses_unique_thread_ids_and_supports_resumption(isolated_client, tmp_path):
    client, _ = isolated_client
    cp_path = str(tmp_path / "dash_checkpoints.db")

    def _fake_initial_state(dry_run: bool = True, **_kwargs):
        return {
            "run_id": "",
            "step_count": 0,
            "applied_jobs": [],
            "emailed_jobs": [],
            "staged_approvals": [],
            "report_summary": {},
        }

    with patch("agent.graph.get_checkpointer", side_effect=lambda: get_checkpointer(cp_path)), \
         patch("agent.graph.build_job_agent_graph", side_effect=lambda checkpointer=None: _build_lightweight_graph(checkpointer)), \
         patch("agent.graph.get_initial_state", side_effect=_fake_initial_state):

        # Run 1
        resp1 = client.post("/api/agent/run", json={})
        assert resp1.status_code == 200
        d1 = resp1.get_json()
        assert d1["status"] == "started"
        assert d1["dry_run"] is True
        assert d1["resumed"] is False
        tid1 = d1["thread_id"]
        assert tid1
        _wait_for_agent_idle()

        # Run 2 (independent run must get a different thread_id)
        resp2 = client.post("/api/agent/run", json={})
        assert resp2.status_code == 200
        d2 = resp2.get_json()
        tid2 = d2["thread_id"]
        assert tid2
        assert tid1 != tid2
        _wait_for_agent_idle()

        # Verify no checkpointer errors in buffer and checkpoints persisted for both threads
        assert not any("[AGENT ERROR]" in line for line in dash_app.agent_log_buffer)
        cp = get_checkpointer(cp_path)
        try:
            t1 = cp.get_tuple({"configurable": {"thread_id": tid1}})
            t2 = cp.get_tuple({"configurable": {"thread_id": tid2}})
            assert t1 is not None
            assert t2 is not None
            assert t1.checkpoint["channel_values"]["run_id"] == tid1
            assert t2.checkpoint["channel_values"]["run_id"] == tid2
        finally:
            cp.conn.close()

        # Run 3: Resume existing thread_id (retains same thread_id)
        resp3 = client.post("/api/agent/run", json={"thread_id": tid1})
        assert resp3.status_code == 200
        d3 = resp3.get_json()
        assert d3["resumed"] is True
        assert d3["thread_id"] == tid1
        _wait_for_agent_idle()
        assert not any("[AGENT ERROR]" in line for line in dash_app.agent_log_buffer)


# ── Test 7: Dashboard Startup & Login Flow ───────────────────────────────────


def test_dashboard_startup_and_login_flow(isolated_client):
    client, _ = isolated_client

    # Clear session to test login from scratch
    with client.session_transaction() as sess:
        sess.clear()

    resp_health = client.get("/health")
    assert resp_health.status_code == 200
    assert resp_health.get_json()["status"] == "ok"

    resp_unauth = client.get("/api/stats")
    assert resp_unauth.status_code == 401

    resp_bad_pw = client.post(
        "/login",
        json={"password": "definitely_wrong_password"},
        headers={"Accept": "application/json"},
    )
    assert resp_bad_pw.status_code == 401

    with patch.object(cfg, "DASHBOARD_PASSWORD", "test_dash_pw_123"):
        resp_login = client.post(
            "/login",
            json={"password": "test_dash_pw_123"},
            headers={"Accept": "application/json"},
        )
    assert resp_login.status_code == 200
    assert resp_login.get_json()["status"] == "success"

    resp_stats = client.get("/api/stats")
    assert resp_stats.status_code == 200
    assert resp_stats.get_json()["status"] == "success"
