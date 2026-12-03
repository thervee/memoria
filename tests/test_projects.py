"""Projects: an optional, signed project on each memory, so one repo's or product's
memories stay apart from another's. Memories saved without one are in "default" and work
exactly as before, signatures included."""
import asyncio
import copy
import sqlite3

import pytest

import billing
import db
import demo
import identity
import memoria as m
import server
from conftest import settle
from test_billing import actions, chain, on  # noqa: F401 (fixtures)


def run(coro):
    return asyncio.run(coro)


def save(note="Gas spikes at the US open.", topic="crypto", agent="alice", **kw):
    return run(m.save_memory(agent, note, "From the notes.", topic, **kw))


def ids(memories):
    return {x["memory_id"] for x in memories}


def ctx(account, agent):
    class Ctx:
        headers = {server.AGENT_HEADER: agent, server.ACCOUNT_HEADER: account}
    return Ctx()


# ---------- the default project, and signatures ----------

def test_a_memory_saved_without_a_project_is_in_default_and_signed_as_before(store):
    mem = save()
    assert mem["project"] == "default" and mem["verification"] == "verified"
    stored = db.get_memory(mem["memory_id"])
    assert stored["project"] == "default"
    signed = m._signed_content(stored)
    assert b'"project"' not in signed  # "default" is left out of what's signed...
    without = {k: v for k, v in stored.items() if k != "project"}
    assert m._signed_content(without) == signed  # ...so it's the same bytes as before


def test_memories_saved_before_projects_existed_still_verify(store):
    """An older database (no project column) is upgraded on open; its memories land in
    "default" and their signatures still check out."""
    mid = save()["memory_id"]
    db.close()
    raw = sqlite3.connect(db.DB_FILE)  # turn it back into a version-11 database
    raw.execute("DROP INDEX memories_by_project")
    raw.execute("ALTER TABLE memories DROP COLUMN project")
    raw.execute("PRAGMA user_version=11")
    raw.commit()
    raw.close()
    upgraded = db.get_memory(mid)  # (opening it adds the column back)
    assert upgraded["project"] == "default"
    assert m._public(upgraded)["verification"] == "verified"
    assert db.query("PRAGMA user_version")[0][0] == db.SCHEMA_VERSION == 13


def test_a_named_project_is_signed_and_changing_it_breaks_the_signature(store):
    mem = save(project="Memoria ")  # normalised: lowercase, no spaces around
    assert mem["project"] == "memoria" and mem["verification"] == "verified"
    stored = db.get_memory(mem["memory_id"])
    assert b'"project":"memoria"' in m._signed_content(stored)
    assert "Project: memoria" in m._as_text(stored)  # (written into the searchable text)
    for tampered in ("other-app", "default"):
        changed = {**stored, "project": tampered}
        db.put_memory(changed)
        assert m._public(db.get_memory(mem["memory_id"]))["verification"] == "NOT verified"


@pytest.mark.parametrize("bad", ["a", "-app", "my app", "my_app", "x" * 41, "app/1", "café",
                                 12, ["memoria"]])
def test_a_bad_project_is_refused_everywhere(store, bad):
    mid = save()["memory_id"]
    for action in (lambda: m.save_memory("alice", "n", "r", "t", project=bad),
                   lambda: m.find_memory("alice", "gas", project=bad),
                   lambda: m.list_memories("alice", project=bad),
                   lambda: m.export_memories("alice", project=bad),
                   lambda: m.update_memory("alice", mid, "n2", "r", project=bad)):
        with pytest.raises(m.MemoriaError, match="project must be"):
            run(action())
    assert len(m.all_memories()) == 1 and db.get_memory(mid)["note"] == "Gas spikes at the US open."


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_no_project_means_default(store, blank):
    assert save(project=blank)["project"] == "default"


# ---------- filtering, and memories saved with project/<slug> topics ----------

@pytest.fixture
def mixed(store):
    """alice's memories across projects, including older "project/<slug>" topic labels."""
    made = {
        "alpha": save("Alpha uses Postgres.", "db", project="alpha")["memory_id"],
        "beta": save("Beta uses SQLite.", "db", project="beta")["memory_id"],
        "label": save("Alpha session summary.", "project/alpha")["memory_id"],
        "label-sub": save("Alpha deploy notes.", "project/Alpha/deploys")["memory_id"],
        "lookalike": save("Alphabet notes.", "project/alphabet")["memory_id"],
        "other": save("Groceries on Friday.", "home")["memory_id"],
    }
    run(settle())
    return made


def test_without_a_project_everything_is_returned_as_before(mixed):
    assert ids(run(m.list_memories("alice"))) == set(mixed.values())
    assert ids(run(m.find_memory("alice", "alpha beta alphabet groceries", limit=20))) \
        >= {mixed["alpha"], mixed["beta"], mixed["other"]}


def test_a_project_filter_adds_only_matching_project_topic_labels(mixed):
    alpha = {mixed["alpha"], mixed["label"], mixed["label-sub"]}
    assert ids(run(m.list_memories("alice", project="alpha"))) == alpha
    found = run(m.find_memory("alice", "alpha postgres session deploy notes", limit=20,
                              project="alpha"))
    assert ids(found) == alpha  # not "project/alphabet", not beta, not other defaults
    assert ids(run(m.list_memories("alice", project="beta"))) == {mixed["beta"]}
    # "default" means only default memories (labels included, named projects not).
    assert ids(run(m.list_memories("alice", project="default"))) == {
        mixed["label"], mixed["label-sub"], mixed["lookalike"], mixed["other"]}


def test_find_tops_up_from_the_project_when_the_search_finds_little(mixed):
    found = run(m.find_memory("alice", "zebra", limit=5, project="alpha"))
    assert ids(found) == {mixed["alpha"], mixed["label"], mixed["label-sub"]}
    assert run(m.find_memory("alice", "zebra", limit=5)) == []  # (no project: no top-up)


def test_projects_never_cross_accounts_or_permissions(mixed):
    save("Bob's alpha secret.", "db", agent="bob", project="alpha")
    assert ids(run(m.list_memories("alice", project="alpha"))) == {
        mixed["alpha"], mixed["label"], mixed["label-sub"]}


# ---------- update ----------

def test_update_keeps_the_project_unless_asked_and_re_signs_a_move(store):
    mid = save(project="alpha")["memory_id"]
    kept = run(m.update_memory("alice", mid, "Gas spikes at the open.", "edit"))
    assert kept["project"] == "alpha" and kept["verification"] == "verified"
    moved = run(m.update_memory("alice", mid, "Gas spikes at the open.", "move",
                                project="beta"))
    assert moved["project"] == "beta" and moved["verification"] == "verified"
    back = run(m.update_memory("alice", mid, "Gas spikes at the open.", "move", project=""))
    assert back["project"] == "default" and back["verification"] == "verified"


# ---------- export and restore ----------

def test_export_by_project_and_restore_keeps_it(mixed):
    part = run(m.export_memories("alice", project="alpha"))["parts"][0]
    assert {x["id"] for x in part["memories"]} == {mixed["alpha"], mixed["label"],
                                                   mixed["label-sub"]}
    assert {x["project"] for x in part["memories"]} == {"alpha", "default"}
    for mid in (mixed["alpha"], mixed["label"], mixed["label-sub"]):
        run(m.delete_memory("alice", mid))
    result = run(m.restore_memories("alice", part))
    assert result["restored_count"] == 3 and result["refused"] == []
    back = m._public(db.get_memory(mixed["alpha"]))
    assert back["project"] == "alpha" and back["verification"] == "verified"
    # Into another agent: still in its project, signed again by the new owner.
    run(m.delete_memory("alice", mixed["alpha"]))
    copied = run(m.restore_memories("bob", part))["restored"]
    shown = [m._public(db.get_memory(x["memory_id"])) for x in copied]
    assert {x["project"] for x in shown if x["restored_from"] == mixed["alpha"]} == {"alpha"}
    assert all(x["verification"] == "verified" for x in shown)


def test_an_export_from_before_projects_restores_into_default(store):
    mid = save()["memory_id"]
    part = run(m.export_memories("alice"))["parts"][0]
    old = copy.deepcopy(part)
    for mem in old["memories"]:
        mem.pop("project")  # what an older export looks like
    old["signature"] = identity.sign("alice", m._export_content(old))
    run(m.delete_memory("alice", mid))
    result = run(m.restore_memories("alice", old))
    assert result["restored_count"] == 1
    back = m._public(db.get_memory(mid))
    assert back["project"] == "default" and back["verification"] == "verified"


def test_a_changed_project_in_an_export_is_refused(store):
    mid = save(project="alpha")["memory_id"]
    part = run(m.export_memories("alice"))["parts"][0]
    part["memories"][0]["project"] = "beta"  # the memory's own signature no longer matches
    part["signature"] = identity.sign("alice", m._export_content(part))
    run(m.delete_memory("alice", mid))
    result = run(m.restore_memories("alice", part))
    assert result["restored_count"] == 0 and "signature" in result["refused"][0]["why"]


# ---------- list_projects ----------

def test_list_projects_shows_what_this_agent_can_see(mixed):
    save("Bob shares gamma.", "db", agent="bob", project="gamma", visibility="shared",
         shared_with=["alice"])
    save("Bob keeps delta.", "db", agent="bob", project="delta")  # private: not alice's
    assert run(m.list_projects("alice")) == {
        "projects": ["default", "alpha", "beta", "gamma"]}
    # (only real project values: "project/alphabet" topics don't make a project)
    assert run(m.list_projects("bob")) == {"projects": ["delta", "gamma"]}


def test_list_projects_with_no_memories_is_empty(store):
    assert run(m.list_projects("carol")) == {"projects": []}


# ---------- over MCP, and billing ----------

def test_list_projects_is_free_and_save_with_a_project_still_costs_one(on):
    run(m.save_memory("trader", "Acme renews.", "r", "t", account="acme", project="crm"))
    billing.balance("acme")
    before = actions("acme")
    listed = run(server.list_projects(ctx("acme", "trader")))
    assert listed["projects"] == ["crm"] and actions("acme") == before  # free
    run(server.save_memory("Acme pays late.", "r", "t", ctx("acme", "trader"), project="crm"))
    assert actions("acme") == before - 1  # a save still costs 1 action


@pytest.mark.parametrize("tool", ["save", "find", "list", "update", "export"])
def test_a_bad_project_is_refused_before_any_charge(on, tool):
    mid = run(m.save_memory("trader", "Acme renews.", "r", "t", account="acme"))["memory_id"]
    billing.balance("acme")
    before = actions("acme")
    c = ctx("acme", "trader")
    call = {"save": lambda: server.save_memory("n", "r", "t", c, project="Bad Slug!"),
            "find": lambda: server.find_memory("acme", c, project="Bad Slug!"),
            "list": lambda: server.list_memories(c, project="Bad Slug!"),
            "update": lambda: server.update_memory(mid, "n2", "r", c, project="Bad Slug!"),
            "export": lambda: server.export_memories(c, project="Bad Slug!")}[tool]
    with pytest.raises(server.ToolError, match="project must be"):
        run(call())
    assert actions("acme") == before


def test_the_demo_key_cannot_list_projects(store, monkeypatch):
    monkeypatch.setattr(demo, "is_read_only", lambda account: True)
    with pytest.raises(server.ToolError, match="demo key"):
        run(server.list_projects(ctx("demo", "agent-a")))


def test_projects_over_mcp(memoria_url, devs):
    from memoria_client import Memoria

    async def scenario():
        async with Memoria(api_key=devs["acme/trader"], url=memoria_url) as trader:
            saved = await trader.save("Acme renews.", reason="r", topic="crm", project="crm-app")
            assert saved["project"] == "crm-app"
            assert [x["memory_id"] for x in await trader.list(project="crm-app")] == [
                saved["memory_id"]]
            assert await trader.list(project="other") == []
            assert (await trader.list_projects())["projects"] == ["crm-app"]
            moved = await trader.update(saved["memory_id"], "Acme renews.", "move",
                                        project="other")
            assert moved["project"] == "other"
            export = await trader.export(project="other")
            assert [x["id"] for x in export["parts"][0]["memories"]] == [saved["memory_id"]]
    run(scenario())
