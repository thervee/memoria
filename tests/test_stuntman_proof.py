"""A source that is exactly a Stuntman record link is marked as checkable proof of a
signed practice trade: stored with the memory and shown in find_memory, list_memories and
the memory viewer. Nothing calls Stuntman. Other links are ordinary sources."""
import asyncio
import socket
import sqlite3
from pathlib import Path

import pytest

import db
import memoria as m
import proofs
import viewer
from conftest import settle
from test_export_restore import one_part
from test_viewer import browse

ADDRESS = "0x" + "aB12" * 10
LINK = f"https://stuntmanhq.xyz/a/{ADDRESS}/t/42"
LABEL = "proof: Stuntman practice trade"


def run(coro):
    return asyncio.run(coro)


def save(source, agent="alice", note="Bought 1 ETH at 3,100 in practice.", account=m.LOCAL):
    return run(m.save_memory(agent, note, "practice trade", "trading/eth", account=account,
                             source=source))


def stored_mark(memory_id):
    return db.query("SELECT proof FROM memories WHERE id = ?", (memory_id,))[0]["proof"]


@pytest.mark.parametrize("link", [
    LINK,
    f"https://stuntmanhq.xyz/a/0x{'0' * 40}/t/0",
    f"https://stuntmanhq.xyz/a/0x{'F' * 40}/t/1234567890",
])
def test_exact_stuntman_links_are_proof(link):
    assert proofs.kind_of(link) == proofs.STUNTMAN_TRADE
    assert proofs.describe(link) == {"kind": "stuntman_practice_trade", "label": LABEL,
                                     "url": link}


@pytest.mark.parametrize("link", [
    f"http://stuntmanhq.xyz/a/{ADDRESS}/t/42",            # not https
    f"https://www.stuntmanhq.xyz/a/{ADDRESS}/t/42",       # another host
    f"https://stuntmanhq.xyz.evil.com/a/{ADDRESS}/t/42",
    f"https://evil.com/?https://stuntmanhq.xyz/a/{ADDRESS}/t/42",
    f"https://STUNTMANHQ.xyz/a/{ADDRESS}/t/42",
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/42/",          # anything after
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/42?x=1",
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/42#top",
    f"see https://stuntmanhq.xyz/a/{ADDRESS}/t/42",       # anything before
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/",             # no number
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/4.2",          # not a whole number
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/-4",
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/042",          # leading zero
    f"https://stuntmanhq.xyz/a/{ADDRESS}/t/４２",          # digits from another script
    "https://stuntmanhq.xyz/a/0x" + "a" * 39 + "/t/42",   # address too short
    "https://stuntmanhq.xyz/a/0x" + "a" * 41 + "/t/42",   # address too long
    "https://stuntmanhq.xyz/a/0x" + "g" * 40 + "/t/42",   # not hex
    "https://stuntmanhq.xyz/a/" + "a" * 40 + "/t/42",     # no 0x
    f"https://stuntmanhq.xyz/b/{ADDRESS}/t/42",           # another path
    f"https://stuntmanhq.xyz/a/{ADDRESS}/x/42",
    "", None, 42,
])
def test_anything_else_is_not_proof(link):
    assert proofs.kind_of(link) is None and proofs.describe(link) is None


def test_a_stuntman_link_is_stored_and_shown_as_proof(store):
    saved = save(LINK)
    assert saved["source"] == LINK and saved["has_source"] is True
    assert saved["proof"] == {"kind": "stuntman_practice_trade", "label": LABEL, "url": LINK}
    assert saved["verification"] == "verified"  # the mark isn't part of what's signed
    assert stored_mark(saved["memory_id"]) == "stuntman_practice_trade"
    assert db.get_memory(saved["memory_id"])["proof"] == "stuntman_practice_trade"


def test_a_near_miss_is_saved_as_a_normal_source(store):
    near = f"https://stuntmanhq.xyz/a/{ADDRESS}/t/42/"
    saved = save(near)
    assert saved["source"] == near and "proof" not in saved
    assert stored_mark(saved["memory_id"]) is None
    plain = save(None, note="No source at all.")
    assert "proof" not in plain and stored_mark(plain["memory_id"]) is None


def test_find_and_list_show_the_proof(store):
    proven = save(LINK)["memory_id"]
    other = save("https://example.com/report", note="ETH looked weak in practice.")["memory_id"]

    async def find_and_list():
        await settle()
        found = await m.find_memory("alice", "practice", topic="trading", limit=10)
        listed = await m.list_memories("alice", topic="trading")
        return found, listed
    found, listed = run(find_and_list())
    for results in (found, listed):
        by_id = {r["memory_id"]: r for r in results}
        assert by_id[proven]["proof"] == {"kind": "stuntman_practice_trade", "label": LABEL,
                                          "url": LINK}
        assert "proof" not in by_id[other]


def test_saving_never_calls_stuntman(store, monkeypatch):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise OSError("no network in this test")
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    saved = save(LINK)
    assert saved["proof"]["url"] == LINK
    assert not [c for c in calls if "stuntmanhq" in repr(c)]


def test_update_keeps_the_proof(store):
    saved = save(LINK)
    updated = run(m.update_memory("alice", saved["memory_id"], "Sold at 3,250 in practice.",
                                  "closed the trade"))
    assert updated["proof"]["url"] == LINK and updated["verification"] == "verified"
    assert stored_mark(saved["memory_id"]) == "stuntman_practice_trade"


def test_a_restored_memory_keeps_the_proof(store):
    saved = save(LINK)
    export = one_part(m.export_memories("alice"))
    assert "proof" not in export["memories"][0]  # (worked out again from the signed source)
    run(m.delete_memory("alice", saved["memory_id"]))
    result = run(m.restore_memories("alice", export))
    assert result["restored_count"] == 1
    (row,) = db.query("SELECT id, proof FROM memories WHERE source = ?", (LINK,))
    assert row["proof"] == "stuntman_practice_trade"
    assert m._public(db.get_memory(row["id"]))["proof"]["label"] == LABEL


def test_older_memories_get_the_mark_when_the_database_opens(store):
    proven = save(LINK)["memory_id"]
    plain = save("https://example.com/report", note="Ordinary source.")["memory_id"]
    path = db.DB_FILE
    db.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE memories DROP COLUMN proof")  # as before the mark existed
    raw.commit()
    raw.close()
    assert stored_mark(proven) == "stuntman_practice_trade"  # opening it adds and fills it
    assert stored_mark(plain) is None


def test_the_viewer_shows_the_proof(store, devs):
    proven = save(LINK, agent="trader", account="acme")["memory_id"]
    run(settle())
    r = browse(devs["acme/trader"])
    assert r.status_code == 200
    (shown,) = [x for x in r.json()["memories"] if x["memory_id"] == proven]
    assert shown["proof"] == {"kind": "stuntman_practice_trade", "label": LABEL, "url": LINK}
    script = (Path(viewer.PAGE_DIR) / "app.js").read_text(encoding="utf-8")
    assert '["Proof", h("a", { href: m.proof.url' in script and "m.proof.label" in script
