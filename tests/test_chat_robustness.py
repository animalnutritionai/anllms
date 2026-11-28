"""
Chat-layer robustness: tool dispatch never raises, request bodies are
validated, and each browser session keeps its OWN last report (a shared
global session would leak one visitor's cow into another's explain_component).
"""

import pytest

pytest.importorskip("nasem_dairy", reason="optional dev/test-only dependency")
pytest.importorskip("flask", reason="chat extra")

from chat import server
from chat.tools import ChatSession

COW = dict(
    bw_kg=650, bcs=3, days_in_milk=100, parity=2, milk_yield_kg=35,
    milk_fat_pct=3.8, milk_true_protein_pct=3.1, milk_lactose_pct=4.85,
)


def test_dispatch_missing_argument_returns_error_not_exception():
    result = ChatSession().dispatch("calculate_lactating_cow_requirements", {})
    assert "error" in result and "bw_kg" in result["error"]


def test_dispatch_unknown_tool_returns_error():
    assert "error" in ChatSession().dispatch("no_such_tool", {})


def test_sessions_are_isolated_and_reused():
    a1 = server._get_session("session-aaaaaaaa")
    a2 = server._get_session("session-aaaaaaaa")
    b = server._get_session("session-bbbbbbbb")
    assert a1 is a2 and a1 is not b


def test_invalid_session_id_gets_throwaway_session():
    assert server._get_session(None) is not server._get_session(None)
    assert server._get_session("x") is not server._get_session("x")  # too short


def test_session_registry_is_capped(monkeypatch):
    monkeypatch.setattr(server, "_MAX_SESSIONS", 3)
    server._SESSIONS.clear()
    for i in range(10):
        server._get_session(f"session-{i:08d}")
    assert len(server._SESSIONS) == 3


def test_one_sessions_report_is_not_visible_to_another():
    a = server._get_session("session-isolate-a")
    b = server._get_session("session-isolate-b")
    assert "error" not in a.dispatch("calculate_lactating_cow_requirements", COW)
    assert "explanation" in a.dispatch("explain_component", {"component": "dmi"})
    assert "error" in b.dispatch("explain_component", {"component": "dmi"})


@pytest.mark.parametrize("payload", [None, [], {"history": []}, {"message": "  "}, {"message": "hi", "history": "x"}])
def test_chat_endpoint_rejects_bad_bodies_with_json_400(payload, monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "test")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://localhost:1")
    resp = server.app.test_client().post("/api/chat", json=payload)
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_access_key_blocks_missing_or_wrong_key_and_allows_right_one(monkeypatch):
    monkeypatch.setenv("ANLLMS_ACCESS_KEY", "s3cret-key")
    monkeypatch.setenv("LITELLM_API_KEY", "test")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://localhost:1")
    client = server.app.test_client()
    body = {"message": "hi", "history": []}

    assert client.post("/api/chat", json=body).status_code == 401
    assert client.post("/api/chat", json=body, headers={"X-Access-Key": "wrong"}).status_code == 401
    unauthorized = client.post("/api/chat", json=body).get_json()
    assert unauthorized["auth_required"] is True
    # Right key gets PAST the gate (the unreachable fake proxy then fails with 502,
    # which proves the request reached the model call).
    assert client.post("/api/chat", json=body, headers={"X-Access-Key": "s3cret-key"}).status_code == 502


def test_health_stays_open_when_key_is_required(monkeypatch):
    monkeypatch.setenv("ANLLMS_ACCESS_KEY", "s3cret-key")
    assert server.app.test_client().get("/api/health").status_code == 200


def test_chat_is_open_when_no_key_configured(monkeypatch):
    monkeypatch.delenv("ANLLMS_ACCESS_KEY", raising=False)
    monkeypatch.setenv("LITELLM_API_KEY", "test")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://localhost:1")
    resp = server.app.test_client().post("/api/chat", json={"message": "hi", "history": []})
    assert resp.status_code == 502  # got past auth to the (unreachable) model
