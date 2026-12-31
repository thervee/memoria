"""start_context: a small pack of an agent's most important memories, for the start of a
session. Stale memories, expired shares and other agents' private memories stay out."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

import billing
import db
import demo
import memoria as m
import server
from test_billing import actions, chain, on  # noqa: F401 (fixtures)
from test_policies import policy, rewrite, save_policy, wallet  # noqa: F401 (fixtures)


def run(coro):
    return asyncio.run(coro)


def save(note, topic="work", agent="alice", account=m.LOCAL, **kw):
    return run(m.save_memory(agent, note, "From the notes.", topic, account=account,
                             **kw))["memory_id"]


def start(agent="alice", account=m.LOCAL, **kw):
    return run(m.start_context(agent, account=account, **kw))


def why(pack):
    return {x["memory_id"]: x["included_because"] for x in pack["memories"]}


def in_the_past(memory_id, column):
    """Let time pass: this end date is now behind the memory."""
    past = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)).isoformat()
    db.execute(f"UPDATE memories SET {column} = ? WHERE id = ?", (past, memory_id))


def ctx(account, agent):
    class Ctx:
        headers = {server.AGENT_HEADER: agent, server.ACCOUNT_HEADER: account}
    return Ctx()


# ---------- what's in the pack ----------

def test_an_empty_account_gets_an_empty_pack(store):
    pack = start()
    assert pack["memories"] == [] and pack["count"] == 0 and pack["more_available"] is False
    assert datetime.fromisoformat(pack["generated_at"]).utcoffset() == timedelta(0)  # UTC


def test_each_memory_says_why_it_was_picked(store):
    plain = save("The office is on the third floor.")
    fact = save("Acme pays in euros.", confidence="high")
    decision = save("We decided to use Postgres.")
    by_topic = save("Postgres, not MySQL.", topic="app/decisions")
    helped = save("Restart the worker when the queue sticks.")
    run(m.record_outcome("alice", helped, "success"))
    pack = start()
    assert why(pack) == {plain: ["recent"], fact: ["high_confidence"],
                         decision: ["recent_decision"], by_topic: ["recent_decision"],
                         helped: ["helped_before"]}
    assert [x["memory_id"] for x in pack["memories"]][:2] == [helped, fact]
    assert pack["memories"][-1]["memory_id"] == plain  # recent ones only fill up
    assert pack["count"] == 5 and pack["more_available"] is False


def test_a_memory_in_two_groups_is_listed_once(store):
    mid = save("We decided to bill monthly.", confidence="high")
    assert why(start()) == {mid: ["high_confidence", "recent_decision"]}
    assert start()["count"] == 1


def test_a_memory_that_failed_does_not_count_as_helping(store):
    mid = save("Token X looked safe.")
    run(m.record_outcome("alice", mid, "failure"))
    assert why(start()) == {mid: ["recent"]}


def test_a_forged_outcome_does_not_count_as_helping(store):
    mid = save("Token X looked safe.")
    run(m.record_outcome("alice", mid, "failure"))
    db.execute("UPDATE outcomes SET result = 'success' WHERE memory_id = ?", (mid,))
    assert why(start()) == {mid: ["recent"]}


def test_every_item_has_the_same_fields_as_find_memory(store):
    save("Acme renews on 1 March.", topic="customers", confidence="high",
         source="https://example.com/contract")
    found = run(m.find_memory("alice", "Acme renews", topic="customers"))[0]
    item = dict(start()["memories"][0])
    assert item.pop("included_because") == ["high_confidence"]
    assert item == found
    assert item["source"] == "https://example.com/contract"
    assert item["saved_by"] == "alice" and item["verification"] == "verified"
    assert item["signed_by"] and item["saved_at"]


def test_a_changed_memory_is_shown_as_not_verified(store):
    mid = save("Acme pays in euros.", confidence="high")
    db.execute("UPDATE memories SET note = 'Acme pays in dollars.' WHERE id = ?", (mid,))
    assert start()["memories"][0]["verification"] == "NOT verified"


def test_a_project_keeps_other_projects_out(store):
    here = save("Uses Vite.", project="my-app", confidence="high")
    there = save("Uses Django.", project="other-app", confidence="high")
    assert set(why(start(project="my-app"))) == {here}
    assert start(project="my-app")["project"] == "my-app"
    assert set(why(start())) == {here, there}
    with pytest.raises(m.MemoriaError, match="project must be"):
        start(project="Not A Project!")


# ---------- shared memories, and what stays out ----------

def test_memories_shared_with_the_agent_are_included(store):
    shared = save("Acme's contact is Dana.", visibility="shared", shared_with=["bob"])
    private = save("Alice's own note.", confidence="high")
    assert why(start("bob")) == {shared: ["shared_with_you"]}
    assert start("carol")["memories"] == []
    assert why(start("alice")) == {shared: ["recent"], private: ["high_confidence"]}


def test_expired_shares_are_left_out_for_others_but_not_the_owner(store):
    mid = save("Acme's contact is Dana.", confidence="high", visibility="shared",
               shared_with=["bob"])
    run(m.record_outcome("bob", mid, "success"))
    assert mid in why(start("bob"))
    in_the_past(mid, "share_expires_at")
    assert start("bob") | {"generated_at": ""} == {
        "memories": [], "count": 0, "more_available": False, "project": None,
        "generated_at": ""}
    assert mid in why(start("alice"))


def test_stale_memories_are_left_out(store):
    later = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
    fresh = save("We decided on the spring discount.", confidence="high", valid_until=later)
    stale = save("We decided on the winter discount.", confidence="high", valid_until=later)
    run(m.record_outcome("alice", stale, "success"))
    assert set(why(start())) == {fresh, stale}
    in_the_past(stale, "valid_until")
    assert set(why(start())) == {fresh}


def test_another_account_never_sees_them(store, devs):
    save("Acme's plan.", agent="analyst", account="acme", confidence="high")
    assert start("analyst", account="acme")["count"] == 1
    assert start("analyst", account="globex")["memories"] == []


# ---------- active policies come first ----------

def test_an_active_policy_always_comes_first(wallet, policy):
    helped = save("Restart the worker when the queue sticks.")
    run(m.record_outcome("alice", helped, "success"))
    for n in range(20):  # newer, and enough to fill the pack on their own
        save(f"Fact number {n}.", confidence="high")
    pack = start()
    first = pack["memories"][0]
    assert first["memory_id"] == policy and first["included_because"] == ["active_policy"]
    assert first["verification"] == "verified"
    assert first["signed_by"].lower() == wallet.address.lower()
    assert pack["count"] == m.START_MAX_ITEMS and helped in why(pack)


def test_policies_keep_to_the_size_limit(wallet, policy):
    second = save_policy(wallet)
    for n in range(12):
        save(f"{n} " + "x" * 3500, confidence="high")
    pack = start()
    assert {x["memory_id"] for x in pack["memories"][:2]} == {policy, second}
    assert sum(len(json.dumps(x, ensure_ascii=False)) for x in pack["memories"]) \
        <= m.START_MAX_CHARS


def test_an_expired_policy_is_left_out(policy):
    in_the_past(policy, "valid_until")
    assert start()["memories"] == []


def test_a_wallet_signature_that_does_not_check_out_is_not_a_policy(policy):
    db.execute("UPDATE memories SET note = 'Trade as much as you like.' WHERE id = ?", (policy,))
    assert why(start()) == {policy: ["recent"]}
    assert start()["memories"][0]["verification"] == "NOT verified"


def test_only_wallet_signed_memories_with_an_end_date_are_policies(wallet, policy):
    ends = db.get_memory(policy)["valid_until"][:10]
    unsigned = save("Trade at most 5 USDG a day.", topic="policy/spending", valid_until=ends)
    follows = save("Bought 50 USDG of ETH.", policy_id=policy, valid_until=ends)
    rewrite(policy, wallet, valid_until=None)
    assert why(start()) == {policy: ["recent"], unsigned: ["recent"],
                            follows: ["recent_decision"]}


def test_a_shared_policy_reaches_the_agents_it_is_shared_with(policy):
    assert start("bob")["memories"] == []
    run(m.share_memory("alice", policy, "shared", ["bob"]))
    assert why(start("bob")) == {policy: ["active_policy", "shared_with_you"]}


def test_a_default_policy_also_applies_inside_a_named_project(policy):
    save("A default note.", confidence="high")
    here = save("Uses Vite.", project="my-app", confidence="high")
    pack = start(project="my-app")
    assert why(pack) == {policy: ["active_policy"], here: ["high_confidence"]}
    assert pack["memories"][0]["memory_id"] == policy


def test_another_projects_policy_stays_out_of_a_named_project(wallet, policy):
    db.execute("UPDATE memories SET project = 'other-app' WHERE id = ?", (policy,))
    assert start(project="my-app")["memories"] == []


# ---------- leaving project out ----------

def test_without_a_project_start_context_covers_all_and_a_save_goes_to_default(store):
    assert ("If you leave project out, start_context includes every project, but "
            "save_memory saves to default.") in server.AUTO_USE_INSTRUCTIONS
    named = save("Uses Vite.", project="my-app")
    plain = save("The office is on the third floor.")
    assert db.get_memory(plain)["project"] == "default"
    assert set(why(start())) == {named, plain}


# ---------- the limits ----------

def test_at_most_15_memories_and_every_group_gets_a_place(store):
    helped = save("Restart the worker when the queue sticks.")
    run(m.record_outcome("alice", helped, "success"))
    decision = save("We decided to use Postgres.")
    shared = save("Bob's tip.", agent="bob", visibility="shared", shared_with=["alice"])
    for n in range(20):  # newer, and enough to fill the pack on their own
        save(f"Fact number {n}.", confidence="high")
    pack = start()
    assert pack["count"] == len(pack["memories"]) == m.START_MAX_ITEMS == 15
    assert {helped, decision, shared} <= set(why(pack))
    assert pack["more_available"] is True


def test_an_old_high_confidence_fact_is_not_crowded_out(store, monkeypatch):
    monkeypatch.setattr(m, "START_POOL", 3)
    fact = save("Acme pays in euros.", confidence="high")
    for n in range(6):
        save(f"Small note {n}.")
    assert why(start())[fact] == ["high_confidence"]


def test_the_total_size_is_capped_and_notes_are_never_cut(store):
    for n in range(12):
        save(f"{n} " + "x" * 3500, confidence="high")
    small = save("A short one.")
    pack = start()
    assert sum(len(json.dumps(x, ensure_ascii=False)) for x in pack["memories"]) \
        <= m.START_MAX_CHARS
    assert 1 < pack["count"] < 13 and pack["more_available"] is True
    assert small in why(pack)  # a smaller one still fits
    assert all(len(x["note"]) > 3500 for x in pack["memories"] if x["memory_id"] != small)


# ---------- the tool ----------

def test_it_costs_one_action_and_a_bad_project_costs_nothing(on):
    billing.balance("acme")
    before = actions("acme")
    c = ctx("acme", "trader")
    assert run(server.start_context(c))["memories"] == []
    assert actions("acme") == before - 1
    with pytest.raises(server.ToolError, match="project must be"):
        run(server.start_context(c, project="Not A Project!"))
    assert actions("acme") == before - 1


def test_the_demo_key_cannot_use_it(store, monkeypatch):
    monkeypatch.setattr(demo, "is_read_only", lambda account: True)
    with pytest.raises(server.ToolError, match="demo key"):
        run(server.start_context(ctx("demo", "agent-a")))


def test_start_context_over_mcp(memoria_url, devs):
    from memoria_client import Memoria

    async def scenario():
        async with Memoria(api_key=devs["acme/trader"], url=memoria_url) as trader:
            assert (await trader.start_context())["memories"] == []
            saved = await trader.save("Acme renews on 1 March.", reason="r", topic="customers",
                                      confidence="high", project="crm")
            pack = await trader.start_context(project="crm")
            assert [x["memory_id"] for x in pack["memories"]] == [saved["memory_id"]]
            assert (await trader.start_context(project="other"))["memories"] == []
    run(scenario())
