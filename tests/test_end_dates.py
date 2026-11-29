"""Memory end dates: save_memory's and update_memory's optional valid_until.

After its end date a memory is kept, still readable and still verified, but shown as
"stale" and ranked below fresh memories that match about as well.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import billing
import db
import memoria as m
import server
from conftest import settle
from test_billing import actions, chain, on  # noqa: F401 (fixtures)


def run(coro):
    return asyncio.run(coro)


def days_ahead(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


def save(note="Acme's discount ends soon.", **kw):
    return run(m.save_memory("alice", note, "From the contract.", "customers", **kw))


def age(memory_id, agent="alice"):
    """Let time pass: the memory's end date is now behind it (signed, as if saved then)."""
    mem = db.get_memory(memory_id)
    mem["valid_until"] = (datetime.now(timezone.utc).replace(microsecond=0)
                          - timedelta(hours=1)).isoformat()
    m._sign(mem, agent)
    db.put_memory(mem)


def ctx(account, agent):
    class Ctx:
        headers = {server.AGENT_HEADER: agent, server.ACCOUNT_HEADER: account}
    return Ctx()


def test_a_memory_with_no_end_date_works_as_before(store):
    mem = save()
    assert mem["valid_until"] is None and mem["stale"] is False
    assert mem["verification"] == "verified"
    stored = db.get_memory(mem["memory_id"])
    assert "valid_until" not in stored
    assert b"valid_until" not in m._signed_content(stored)  # signed exactly as before
    run(settle())
    found = run(m.find_memory("alice", "Acme discount"))[0]
    assert found["stale"] is False and found["valid_until"] is None


def test_a_memory_before_its_end_date_is_fresh_and_its_date_is_signed(store):
    mem = save(valid_until=days_ahead(7))
    assert mem["valid_until"] == days_ahead(7) + "T23:59:59+00:00"  # the end of that day, UTC
    assert mem["stale"] is False and mem["verification"] == "verified"
    run(settle())
    assert run(m.find_memory("alice", "Acme discount"))[0]["stale"] is False
    assert run(m.list_memories("alice"))[0]["stale"] is False
    # The end date is signed: changing it afterwards breaks the signature.
    stored = db.get_memory(mem["memory_id"])
    stored["valid_until"] = days_ahead(300) + "T23:59:59+00:00"
    db.put_memory(stored)
    assert m._public(db.get_memory(mem["memory_id"]))["verification"] == "NOT verified"


@pytest.mark.parametrize("given, stored", [
    ("2027-01-15T18:00:00Z", "2027-01-15T18:00:00+00:00"),
    ("2027-01-15T18:00:00+02:00", "2027-01-15T16:00:00+00:00"),  # turned into UTC
    ("2027-01-15T18:00:00", "2027-01-15T18:00:00+00:00"),        # no zone: taken as UTC
])
def test_dates_and_times_are_kept_in_utc(store, given, stored):
    assert save(valid_until=given)["valid_until"] == stored


def test_a_memory_after_its_end_date_is_stale_but_still_readable_and_verified(store):
    mid = save(valid_until=days_ahead(3))["memory_id"]
    age(mid)
    run(settle())
    found = run(m.find_memory("alice", "Acme discount"))
    assert [x["memory_id"] for x in found] == [mid]  # never deleted, still found
    assert found[0]["stale"] is True and found[0]["valid_until"]
    assert found[0]["verification"] == "verified"
    listed = run(m.list_memories("alice"))[0]
    assert listed["stale"] is True and listed["verification"] == "verified"
    assert m.memory_versions(mid)["stale"] is True  # the dashboard's read view too
    # It can still be updated, and given a new end date.
    updated = run(m.update_memory("alice", mid, "Acme's discount was extended.", "renewed",
                                  valid_until=days_ahead(30)))
    assert updated["stale"] is False and updated["verification"] == "verified"


def test_an_update_without_valid_until_keeps_the_end_date(store):
    mem = save(valid_until=days_ahead(10))
    updated = run(m.update_memory("alice", mem["memory_id"], "Changed.", "r"))
    assert updated["valid_until"] == mem["valid_until"]


@pytest.fixture
def scored(store, monkeypatch):
    """The fake search scores memories by these distances from the question."""
    distance = {}

    async def search(query, query_type, datasets, top_k):
        store._call("search")
        hits = [{"document_id": data_id, "text": doc["text"],
                 "score": next(d for note, d in distance.items() if note in doc["text"])}
                for data_id, doc in store.docs.items()
                if doc["processed"] and doc["dataset"] in datasets]
        hits.sort(key=lambda hit: hit["score"])
        return [{"search_result": hits}]
    monkeypatch.setattr(store, "search", search)
    return distance


def test_stale_ranks_below_fresh_with_similar_relevance(scored):
    scored.update({"Gas spikes at the US open.": 0.200, "Gas spikes at the open.": 0.210})
    stale = save("Gas spikes at the US open.", valid_until=days_ahead(2))["memory_id"]
    fresh = save("Gas spikes at the open.")["memory_id"]
    run(settle())
    assert run(m.find_memory("alice", "When does gas spike?"))[0]["memory_id"] == stale
    age(stale)  # its end date passes: the slightly weaker fresh match now comes first
    assert [x["memory_id"] for x in run(m.find_memory("alice", "When does gas spike?"))] \
        == [fresh, stale]


def test_a_stale_memory_that_matches_much_better_still_comes_first(scored):
    scored.update({"Gas spikes at the US open.": 0.10, "Rain in Lisbon.": 0.45})
    stale = save("Gas spikes at the US open.", valid_until=days_ahead(2))["memory_id"]
    save("Rain in Lisbon.")
    run(settle())
    age(stale)
    assert run(m.find_memory("alice", "When does gas spike?"))[0]["memory_id"] == stale


BAD_DATES = ["2020-01-01", (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
             days_ahead(5 * 365 + 30), "tomorrow", "2027-13-01", "05/12/2027", 20271205]


@pytest.mark.parametrize("bad", BAD_DATES)
def test_a_bad_or_past_date_is_refused_with_no_charge(on, bad):
    mid = run(m.save_memory("trader", "Acme renews.", "r", "t", account="acme"))["memory_id"]
    billing.balance("acme")
    before = (actions("acme"), db.query("SELECT writes FROM usage WHERE account = 'acme'")[0][0])
    with pytest.raises(server.ToolError, match="valid_until"):
        run(server.save_memory("Acme renews.", "r", "t", ctx("acme", "trader"),
                               valid_until=bad))
    with pytest.raises(server.ToolError, match="valid_until"):
        run(server.update_memory(mid, "Acme renews later.", "moved", ctx("acme", "trader"),
                                 valid_until=bad))
    after = (actions("acme"), db.query("SELECT writes FROM usage WHERE account = 'acme'")[0][0])
    assert after == before  # no action taken, no daily write used
    assert db.get_memory(mid)["note"] == "Acme renews."


def test_valid_until_is_kept_through_export_and_restore(on):
    fresh = run(m.save_memory("trader", "Discount ends soon.", "r", "t", account="acme",
                              valid_until=days_ahead(20)))
    old = run(m.save_memory("trader", "Old promo.", "r", "t", account="acme",
                            valid_until=days_ahead(2)))
    age(old["memory_id"], "acme/trader")
    part = run(m.export_memories("trader", account="acme"))["parts"][0]
    by_id = {mem["id"]: mem for mem in part["memories"]}
    assert by_id[fresh["memory_id"]]["valid_until"] == fresh["valid_until"]
    assert by_id[fresh["memory_id"]]["stale"] is False and by_id[old["memory_id"]]["stale"]

    # same agent: delete and restore
    for mid in by_id:
        run(m.delete_memory("trader", mid, account="acme"))
    assert run(m.restore_memories("trader", part, account="acme"))["restored_count"] == 2
    back = m._public(db.get_memory(fresh["memory_id"]))
    assert back["valid_until"] == fresh["valid_until"] and back["stale"] is False
    assert back["verification"] == "verified"
    assert m._public(db.get_memory(old["memory_id"]))["stale"] is True

    # another account: the end dates come along, signed again by the new owner
    copies = run(m.restore_memories("analyst", part, account="globex"))["restored"]
    for item in copies:
        shown = m._public(db.get_memory(item["memory_id"]))
        assert shown["valid_until"] == by_id[item["restored_from"]]["valid_until"]
        assert shown["verification"] == "verified"
