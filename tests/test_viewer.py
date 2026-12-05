"""The memory viewer (viewer.py): a private, read-only page for browsing what ONE API key
may read. Free to browse, rate-limited, and never shows anything about other accounts."""
import asyncio
import hashlib
import json
import secrets
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import accounts
import billing
import db
import demo
import identity
import limits
import memoria as m
import server
import viewer
from conftest import settle
from test_billing import actions, chain, on  # noqa: F401 (fixtures)

SITE = "https://www.memoriaagent.site"


def run(coro):
    return asyncio.run(coro)


def client(ip="203.0.113.80"):
    return TestClient(viewer.app, base_url="https://memoria.example", client=(ip, 5000))


def browse(key, ip="203.0.113.80", path="/api/viewer/memories", **params):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return client(ip).get(path, params=params, headers=headers)


def save(agent, note, topic="customers", account="acme", **kw):
    return run(m.save_memory(agent, note, "From the notes.", topic, account=account,
                             **kw))["memory_id"]


@pytest.fixture
def people(store, devs):
    """acme/trader's own memory, one acme/analyst keeps private, one analyst shares with
    trader, and globex's memories (another account)."""
    made = {
        "own": save("trader", "Acme renews on 1 March."),
        "private": save("analyst", "Analyst's private hunch.", topic="hunches"),
        "shared": save("analyst", "Acme pays late.", visibility="shared",
                       shared_with=["trader"]),
        "other": save("trader", "Globex secret plan.", account="globex"),
    }
    run(settle())
    return devs, made


def ids(response):
    return [x["memory_id"] for x in response.json()["memories"]]


# ---------- the page ----------

def test_the_page_loads_without_a_key_with_security_headers():
    for path, kind in (("/viewer", "text/html"), ("/viewer/", "text/html"),
                       ("/viewer/app.css", "text/css"), ("/viewer/app.js", "text/javascript")):
        r = client().get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind)
        assert r.headers["cache-control"] == "no-store"
        csp = r.headers["content-security-policy"]
        for rule in ("default-src 'self'", "img-src 'self' data:", "frame-ancestors 'none'",
                     "base-uri 'none'", "form-action 'self'"):
            assert rule in csp
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
    assert "Paste your agent API key" in client().get("/viewer").text


def test_the_page_script_never_inserts_memory_text_as_html():
    script = (Path(viewer.PAGE_DIR) / "app.js").read_text(encoding="utf-8")
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in script
    assert "createTextNode" in script  # every memory field goes in as text
    # The key: sessionStorage at most, sent only as a header.
    assert "localStorage." not in script and "document.cookie" not in script
    assert 'Authorization: "Bearer " + state.key' in script
    page = (Path(viewer.PAGE_DIR) / "index.html").read_text(encoding="utf-8")
    assert "<form" not in page  # (a form could put the key in the address or history)


# ---------- the key ----------

def test_no_key_a_bad_key_or_a_login_pass_gets_401(store, devs):
    for key in (None, "mem_nope_nothing", devs["acme/trader"] + "x",
                identity.make_token("alice")):  # this laptop's login passes don't work here
        r = browse(key)
        assert r.status_code == 401 and "API key isn't valid" in r.json()["message"]
        assert r.headers["www-authenticate"] == "Bearer"
        assert r.headers["cache-control"] == "no-store"


def test_wrong_keys_count_toward_the_lockout(store, devs, monkeypatch):
    monkeypatch.setattr(limits, "failed_logins", limits.Window(2, 600))
    for _ in range(2):
        assert browse("mem_nope_nothing", ip="203.0.113.81").status_code == 401
    r = browse(devs["acme/trader"], ip="203.0.113.81")  # even a good key, from that address
    assert r.status_code == 429 and r.headers["retry-after"]


# ---------- what a key may see ----------

def test_only_this_agents_own_and_shared_memories_never_another_account(people):
    devs, made = people
    r = browse(devs["acme/trader"])
    assert r.status_code == 200
    assert set(ids(r)) == {made["own"], made["shared"]}  # not analyst's private, not globex
    assert r.json()["paging"]["total"] == 2
    assert set(ids(browse(devs["acme/analyst"]))) == {made["private"], made["shared"]}
    assert ids(browse(devs["globex/trader"])) == [made["other"]]
    assert ids(browse(devs["globex/analyst"])) == []


def test_each_memory_has_its_public_fields_and_outcomes(people):
    devs, made = people
    run(m.record_outcome("trader", made["shared"], "success", account="acme"))
    shown = {x["memory_id"]: x for x in browse(devs["acme/trader"]).json()["memories"]}
    mem = shown[made["shared"]]
    for field in ("note", "reason", "topic", "project", "confidence", "source", "saved_at",
                  "valid_until", "stale", "verification", "verification_detail",
                  "word_search_only", "saved_by", "visibility", "shared_with", "outcomes"):
        assert field in mem
    assert mem["verification"] == "verified" and mem["outcomes"]["success"] == 1


def test_no_platform_wide_counts_and_no_secrets_in_the_answers(people):
    devs, made = people
    key = devs["acme/trader"]
    page = browse(key)
    assert set(page.json()) == {"memories", "paging"}
    assert set(page.json()["paging"]) == {"offset", "limit", "total", "has_more"}
    meta = browse(key, path="/api/viewer/meta").json()
    assert set(meta) == {"account", "agent", "projects", "topics"}
    assert meta["account"] == "acme" and meta["agent"] == "trader"
    assert meta["topics"] == ["customers"] and meta["projects"] == ["default"]
    for text in (page.text, json.dumps(meta)):
        assert key not in text and "globex" not in text.lower() and "hunch" not in text.lower()
    log = m.ACTIVITY_FILE.read_text() if m.ACTIVITY_FILE.exists() else ""
    assert key not in log  # never logged


# ---------- filters, search, order and paging ----------

def test_filters_word_search_order_and_paging(store, devs, monkeypatch):
    key = devs["acme/trader"]
    from datetime import datetime, timedelta, timezone
    from itertools import count
    tick, start = count(), datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(m, "_now", lambda: (start + timedelta(seconds=next(tick))).isoformat())
    # (so each memory is saved at its own time)
    older = save("trader", "Acme renewal notes.", topic="customers/acme", project="crm")
    newer = save("trader", "Initech pays in euros.", topic="customers/initech")
    unrelated = save("trader", "Lunch is at noon.", topic="customers-old")
    newest = save("trader", "Acme moved its renewal.", topic="customers/acme", project="crm")
    run(settle())
    # newest first (never ranked by outcomes)
    assert ids(browse(key)) == [newest, unrelated, newer, older]
    # topic: that topic and everything under it ("customers" doesn't match "customers-old")
    assert ids(browse(key, topic="customers")) == [newest, newer, older]
    assert ids(browse(key, topic="customers/acme/")) == [newest, older]
    assert ids(browse(key, project="crm")) == [newest, older]
    # word search: case-insensitive text in the note, reason or topic
    assert ids(browse(key, q="RENEWAL")) == [newest, older]
    assert ids(browse(key, q="initech")) == [newer]  # (in the topic too)
    assert ids(browse(key, q="from the NOTES")) == [newest, unrelated, newer, older]  # reason
    assert ids(browse(key, q="volcano")) == []
    assert ids(browse(key, saved_by="analyst")) == []
    # paging: default 20, capped at 100, offset for further pages
    page = browse(key, limit=2).json()
    assert [x["memory_id"] for x in page["memories"]] == [newest, unrelated]
    assert page["paging"] == {"offset": 0, "limit": 2, "total": 4, "has_more": True}
    last = browse(key, limit=2, offset=2).json()
    assert [x["memory_id"] for x in last["memories"]] == [newer, older]
    assert last["paging"]["has_more"] is False
    assert browse(key, limit=5000).json()["paging"]["limit"] == 100
    assert browse(key).json()["paging"]["limit"] == 20
    for bad in ({"limit": "lots"}, {"offset": -1}, {"project": "Bad Slug!"},
                {"outcome": "great"}, {"topic": "x" * 200}):
        assert browse(key, **bad).status_code == 400


# ---------- read-only, and the demo key ----------

def _demo_key():
    key_id, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
    return key_id, hashlib.sha256(secret.encode()).hexdigest(), f"mem_{key_id}_{secret}"


def test_the_demo_key_can_read_its_samples_and_change_nothing(store, devs, monkeypatch):
    key_id, key_hash, key = _demo_key()  # made for this test: no real demo key anywhere
    monkeypatch.setattr(demo, "KEYS", {key_id: (demo.AGENT_A, key_hash)})
    run(demo.ensure())
    save("trader", "Acme's own memory.")
    shown = browse(key).json()["memories"]
    assert shown and {x["account"] for x in shown} == {demo.ACCOUNT}
    before = db.query("SELECT count(*), max(coalesce(updated_at, created_at)) FROM memories")[0]
    c = client()
    for method in ("post", "put", "patch", "delete"):
        r = getattr(c, method)("/api/viewer/memories", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 405
    after = db.query("SELECT count(*), max(coalesce(updated_at, created_at)) FROM memories")[0]
    assert tuple(before) == tuple(after)


def test_there_is_no_way_to_change_memories_through_the_viewer(people):
    devs, _ = people
    for path in ("/api/viewer/memories/delete", "/api/viewer/share", "/api/viewer/save"):
        assert browse(devs["acme/trader"], path=path).status_code == 404
    for path in ("/viewer", "/viewer/app.js"):
        assert client().post(path).status_code == 405


# ---------- CORS ----------

def test_cors_only_for_the_memoria_website(people):
    devs, _ = people
    headers = {"Authorization": f"Bearer {devs['acme/trader']}"}
    for origin in (SITE, "https://memoriaagent.site"):
        r = client().get("/api/viewer/memories", headers={**headers, "Origin": origin})
        assert r.headers["access-control-allow-origin"] == origin
        pre = client().options("/api/viewer/memories", headers={
            "Origin": origin, "Access-Control-Request-Method": "GET"})
        assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == origin
        assert "authorization" in pre.headers["access-control-allow-headers"]
    other = client().get("/api/viewer/memories", headers={**headers, "Origin": "https://evil.example"})
    assert other.status_code == 200 and "access-control-allow-origin" not in other.headers
    pre = client().options("/api/viewer/memories", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in pre.headers
    for r in (other, pre):
        assert r.headers.get("access-control-allow-origin") != "*"


# ---------- spam protection ----------

def test_too_many_requests_from_one_address_get_429(people, monkeypatch):
    devs, _ = people
    monkeypatch.setattr(limits, "viewer_per_ip", limits.Window(3, 60))
    for _ in range(3):
        assert browse(devs["acme/trader"], ip="203.0.113.90").status_code == 200
    r = browse(devs["acme/trader"], ip="203.0.113.90")
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    assert browse(devs["acme/trader"], ip="203.0.113.91").status_code == 200  # others are fine


def test_the_accounts_own_request_limits_apply(people, monkeypatch):
    devs, _ = people
    real = accounts.limits
    monkeypatch.setattr(accounts, "limits", lambda account: {
        **real(account), "requests_per_minute": 2} if account == "acme" else real(account))
    for n in range(2):
        assert browse(devs["acme/trader"], ip=f"203.0.113.10{n}").status_code == 200
    r = browse(devs["acme/trader"], ip="203.0.113.109")  # a new address, same agent
    assert r.status_code == 429 and "This agent is sending too many requests" in r.json()["message"]


# ---------- free to browse; MCP listing still costs ----------

def test_browsing_is_free_and_mcp_list_memories_still_costs_one(on):
    save("trader", "Acme renews on 1 March.")
    billing.balance("acme")
    before = actions("acme")
    for _ in range(3):
        assert browse(on["acme/trader"]).status_code == 200
        assert browse(on["acme/trader"], path="/api/viewer/meta").status_code == 200
    assert actions("acme") == before  # the viewer uses no actions

    class Ctx:
        headers = {server.AGENT_HEADER: "trader", server.ACCOUNT_HEADER: "acme"}
    run(server.list_memories(Ctx()))
    assert actions("acme") == before - 1  # MCP list_memories: still 1 action


# ---------- routing ----------

def test_the_viewer_sits_beside_mcp_without_changing_it(store, devs):
    app = TestClient(server.build_app(), base_url="https://memoria.example",
                     client=("203.0.113.95", 5000))
    assert app.get("/viewer").status_code == 200  # no key needed for the page
    assert app.get("/api/viewer/memories").status_code == 401  # the API checks its own key
    ok = app.get("/api/viewer/memories", headers={"Authorization": f"Bearer {devs['acme/trader']}"})
    assert ok.status_code == 200
    mcp = app.post("/mcp", json={})
    assert mcp.status_code == 401 and mcp.headers["access-control-allow-origin"] == "*"
