"""Word-search-only topics: per-account topic prefixes whose memories are never sent to
Cognee (no add, update or graph-building run), so Gemini never sees their text. They stay in
Memoria's database and find_memory finds them by shared words only."""
import asyncio

import pytest

import billing
import db
import demo
import memoria as m
import server
from conftest import settle
from test_billing import actions, chain, on  # noqa: F401 (fixtures)


def run(coro):
    return asyncio.run(coro)


def save(note, topic, agent="alice", account=m.LOCAL, **kw):
    return run(m.save_memory(agent, note, "From the receipts.", topic, account=account, **kw))


def set_topics(action, topics, agent="alice", account=m.LOCAL):
    return run(m.set_word_search_topics(agent, action, topics, account=account))


def found(query, agent="alice", account=m.LOCAL, **kw):
    return [x["memory_id"] for x in run(m.find_memory(agent, query, account=account, **kw))]


def sent_to_cognee(store):
    return sum(store.count(name) for name in ("add", "update", "cognify"))


def ctx(account, agent):
    class Ctx:
        headers = {server.AGENT_HEADER: agent, server.ACCOUNT_HEADER: account}
    return Ctx()


# ---------- never sent to Cognee, still found by words ----------

def test_a_memory_under_a_word_search_only_topic_never_reaches_cognee(store):
    assert set_topics("add", ["sigil"]) == {"topics": ["sigil"]}
    mem = save("Sigil receipt 42 was issued to the treasury.", "sigil/receipts")
    assert mem["word_search_only"] is True and mem["processing"] is False
    run(settle())
    assert sent_to_cognee(store) == 0 and store.docs == {}
    stored = db.get_memory(mem["memory_id"])
    assert stored["needs_sync"] is False and "data_id" not in stored
    listed = run(m.list_memories("alice"))[0]
    assert listed["word_search_only"] is True and listed["processing"] is False


def test_it_is_found_by_shared_words_with_or_without_a_topic_filter(store):
    set_topics("add", ["sigil"])
    mid = save("Sigil receipt 42 was issued to the treasury.", "sigil/receipts")["memory_id"]
    run(settle())
    assert found("which receipt went to the treasury?") == [mid]
    assert found("treasury receipt", topic="sigil") == [mid]
    result = run(m.find_memory("alice", "treasury receipt"))[0]
    assert result["word_search_only"] is True
    assert found("volcanoes erupting in Iceland") == []  # no shared words: not returned


@pytest.mark.parametrize("topic, covered", [
    ("sigil", True), ("sigil/receipts", True), ("SIGIL/Receipts", True), ("sigil/", True),
    ("sigilvault", False), ("mysigil", False), ("the-sigil-notes", False), ("notes/sigil", False),
])
def test_a_prefix_covers_its_topic_and_everything_under_it_only(store, topic, covered):
    set_topics("add", [" Sigil/ "])  # stored lowercase, without spaces or trailing slashes
    assert run(m.list_word_search_topics("alice")) == {"topics": ["sigil"]}
    assert m.topic_is_word_search_only(m.LOCAL, topic) is covered
    mid = save("A note.", topic)["memory_id"]
    in_sql = {x["id"] for x in db.visible_memories(m.LOCAL, "alice", topic_prefixes=["sigil"])}
    assert (mid in in_sql) is covered  # the database's matching agrees


def test_a_normal_memory_still_goes_to_cognee_and_meaning_search(store):
    set_topics("add", ["sigil"])
    mem = save("Octopuses have three hearts.", "animals/sea")
    assert mem["word_search_only"] is False and mem["processing"] is True
    run(settle())
    stored = db.get_memory(mem["memory_id"])
    assert stored["data_id"] in store.docs and store.count("cognify") == 1
    assert found("octopuses hearts") == [mem["memory_id"]] and "search" in store.calls


# ---------- changing the list ----------

def test_adding_a_prefix_takes_indexed_memories_out_and_removing_puts_them_back(store):
    mid = save("Sigil receipt 42 was issued to the treasury.", "sigil/receipts")["memory_id"]
    run(settle())
    data_id = db.get_memory(mid)["data_id"]
    assert data_id in store.docs

    set_topics("add", ["sigil"])
    stored = db.get_memory(mid)
    assert "data_id" not in stored and stored["needs_sync"] is False
    run(settle())
    assert data_id not in store.docs and store.count("forget") == 1  # Cognee forgot it
    assert found("treasury receipt") == [mid]  # still found, by words

    adds = store.count("add")
    version = db.get_memory(mid)["sync_version"]
    set_topics("remove", ["sigil"])
    assert db.get_memory(mid)["sync_version"] == version + 1  # marked to go back to Cognee
    run(settle())
    back = db.get_memory(mid)
    assert back["data_id"] in store.docs and store.count("add") == adds + 1
    assert run(m.list_memories("alice"))[0]["word_search_only"] is False


def test_the_worker_takes_out_a_memory_that_got_onto_the_list_some_other_way(store):
    mid = save("Sigil receipt 42.", "sigil/receipts")["memory_id"]
    run(settle())
    data_id = db.get_memory(mid)["data_id"]
    db.set_word_search_topics(m.LOCAL, ["sigil"], by="host", now=m._now())  # (behind its back)
    m._mark_changed(stored := db.get_memory(mid))
    db.put_memory(stored)  # and something asks for it to be synced again
    run(settle())
    assert data_id not in store.docs  # the safety net forgot it instead of sending it
    stored = db.get_memory(mid)
    assert "data_id" not in stored and stored["needs_sync"] is False


def test_update_moving_onto_the_list_forgets_it_and_moving_off_syncs_it(store):
    set_topics("add", ["private-notes"])
    mid = save("Supplier pays on Fridays.", "finance")["memory_id"]
    run(settle())
    data_id = db.get_memory(mid)["data_id"]
    updates = store.count("update")

    moved = run(m.update_memory("alice", mid, "Supplier pays on Fridays.", "private",
                                topic="private-notes/finance"))
    assert moved["word_search_only"] is True and moved["processing"] is False
    run(settle())
    assert data_id not in store.docs and store.count("update") == updates  # never updated
    assert "data_id" not in db.get_memory(mid)

    back = run(m.update_memory("alice", mid, "Supplier pays on Fridays.", "public again",
                               topic="finance"))
    assert back["word_search_only"] is False and back["processing"] is True
    run(settle())
    assert db.get_memory(mid)["data_id"] in store.docs


def test_restoring_a_word_search_only_memory_does_not_send_it_to_cognee(store):
    mid = save("Sigil receipt 42.", "sigil/receipts")["memory_id"]
    run(settle())
    part = run(m.export_memories("alice"))["parts"][0]
    run(m.delete_memory("alice", mid))
    run(settle())
    set_topics("add", ["sigil"])
    adds = store.count("add")
    assert run(m.restore_memories("alice", part))["restored_count"] == 1
    restored = db.get_memory(mid)
    assert restored["needs_sync"] is False and "data_id" not in restored
    run(settle())
    assert store.count("add") == adds and store.docs == {}
    # ...and restored into another agent's copy, the same.
    run(m.delete_memory("alice", mid))
    copied = run(m.restore_memories("bob", part))["restored"][0]["memory_id"]
    run(settle())
    assert db.get_memory(copied)["needs_sync"] is False and store.count("add") == adds


def test_one_accounts_list_does_not_affect_another(store, devs):
    set_topics("add", ["sigil"], agent="trader", account="acme")
    theirs = save("Sigil receipt 7.", "sigil/receipts", agent="analyst", account="globex")
    ours = save("Sigil receipt 8.", "sigil/receipts", agent="trader", account="acme")
    assert theirs["word_search_only"] is False and ours["word_search_only"] is True
    run(settle())
    assert db.get_memory(theirs["memory_id"])["data_id"] in store.docs
    assert "data_id" not in db.get_memory(ours["memory_id"])
    assert run(m.list_word_search_topics("analyst", account="globex")) == {"topics": []}
    # Any agent on the account sees and can change the same list.
    assert run(m.list_word_search_topics("analyst", account="acme")) == {"topics": ["sigil"]}


# ---------- the tools: free, and not for the demo key ----------

def test_the_tools_are_free_and_a_save_still_costs_one_action(on):
    billing.balance("acme")
    before = actions("acme")
    c = ctx("acme", "trader")
    assert run(server.set_word_search_topics("add", ["sigil", "private-notes"], c))["topics"] \
        == ["private-notes", "sigil"]
    assert run(server.list_word_search_topics(c))["topics"] == ["private-notes", "sigil"]
    assert run(server.set_word_search_topics("remove", ["private-notes"], c))["topics"] == ["sigil"]
    assert actions("acme") == before  # all free
    saved = run(server.save_memory("Sigil receipt 9.", "r", "sigil/receipts", c))
    assert saved["word_search_only"] is True and actions("acme") == before - 1
    run(server.find_memory("sigil receipt", c))
    assert actions("acme") == before - 2  # a search still costs 1


def test_the_demo_key_cannot_list_or_set_word_search_topics(store, monkeypatch):
    monkeypatch.setattr(demo, "is_read_only", lambda account: True)
    for call in (lambda: server.list_word_search_topics(ctx("demo", "agent-a")),
                 lambda: server.set_word_search_topics("add", ["x"], ctx("demo", "agent-a"))):
        with pytest.raises(server.ToolError, match="demo key"):
            run(call())


@pytest.mark.parametrize("action, topics, error", [
    ("add", [""], "can't be empty"),
    ("add", ["   ", "sigil"], "can't be empty"),
    ("add", ["/"], "can't be empty"),
    ("add", ["x" * 101], "characters at most"),
    ("add", [7], "must be text"),
    ("add", [], "at least one"),
    ("delete", ["sigil"], "action must be"),
    ("add", "not-a-list-but-ok", None),
])
def test_bad_prefixes_are_refused_and_the_list_is_left_alone(store, action, topics, error):
    set_topics("add", ["keep"])
    if error is None:  # (a single string is taken as one prefix)
        assert set_topics(action, topics)["topics"] == ["keep", "not-a-list-but-ok"]
        return
    with pytest.raises(m.MemoriaError, match=error):
        set_topics(action, topics)
    assert run(m.list_word_search_topics("alice")) == {"topics": ["keep"]}


def test_the_list_is_capped_at_50(store):
    set_topics("replace", [f"topic-{n}" for n in range(50)])
    with pytest.raises(m.MemoriaError, match="50 word-search-only topics at most"):
        set_topics("add", ["one-more"])
    assert len(run(m.list_word_search_topics("alice"))["topics"]) == 50
    assert set_topics("replace", [])["topics"] == []  # an empty replace clears it


def test_word_search_topics_over_mcp(memoria_url, devs):
    from memoria_client import Memoria

    async def scenario():
        async with Memoria(api_key=devs["acme/trader"], url=memoria_url) as trader:
            assert (await trader.set_word_search_topics("add", ["sigil"]))["topics"] == ["sigil"]
            assert (await trader.list_word_search_topics())["topics"] == ["sigil"]
            saved = await trader.save("Sigil receipt 10.", reason="r", topic="sigil")
            assert saved["word_search_only"] is True
            assert [x["memory_id"] for x in await trader.find("sigil receipt")] == [
                saved["memory_id"]]
    run(scenario())
