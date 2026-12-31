"""Memoria's memory engine: save, find and update labelled memories with Cognee.

Every memory carries four labels: which agent wrote it, when, its topic,
and a confidence level (low / medium / high).

Every memory belongs to one ACCOUNT: "local" for this laptop's own agents, or a
developer's account when Memoria is hosted online (see accounts.py). Agents only
ever see memories of their own account, and each account has its own Cognee
dataset, so one developer's searches never touch another's memories.

Every memory also has a visibility setting:
  - private: only the agent that wrote it can find or update it.
  - shared:  the writer plus the agent IDs listed in shared_with.

Every memory is signed (Ed25519) by the agent that saved or last updated it.
find_memory re-checks the signature and reports "verified" or "NOT verified".
The signature covers the memory's content and authorship labels (ID, topic,
confidence, note, reason, who wrote it and when) but not its sharing settings.

Where things are kept (all inside the memory_store folder):
  - memoria.db: Memoria's database (see db.py): every memory with its labels,
    signature and history, the agents, each account's usage and the list of
    deleted memories still to be removed from Cognee.
  - Cognee's databases: the memories again, plus the knowledge graph Cognee
    builds from them (used for searching).
  - activity.log: who saved, searched or updated what, and when.

Saving is fast: save, update and delete only change Memoria's database and answer
straight away. A background worker then does the slow part (Cognee reading the
memory with Gemini and adding it to the knowledge graph), one job at a time,
grouping memories that arrive together into one run (at most RUN_SIZE of them, so
a burst of saves can't make one run use too much memory).

Cognee and its search model are only loaded the first time they're needed (a search
of stored memories, or background work), not at start-up, to keep memory use low.
After every background run Memoria frees what it can and logs how much memory it
uses ("Memoria memory: ... MB"), so it can be watched in the host's logs. Until it is done the
memory is marked "processing" and find_memory finds it by its exact words.
Nothing is lost if Memoria stops: the worker picks up unfinished work next start.
"""
import asyncio
import contextvars
import ctypes
import gc
import json
import os
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID

import accounts
import anchors
import db
import identity
import limits
import proofs
import receipts
import staking
import walletsig
import stuntman
from paths import STORE

cognee = None  # Cognee, loaded the first time it's needed: see _engine()

DATASET = "memoria"
ACTIVITY_FILE = STORE / "activity.log"
LOCAL = identity.LOCAL

CONFIDENCE_LEVELS = ("low", "medium", "high")
VISIBILITY_LEVELS = ("private", "shared")
# Agent IDs are short and simple: lowercase letters, numbers and dashes, e.g. "claude-code".
AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
# Spam protection: the longest text accepted, for everyone.
MAX_LENGTHS = {"note": 4000, "new_note": 4000, "reason": 2000, "topic": 100, "query": 1000,
               "memory_id": 40}
MAX_SHARED_WITH = 20
MIN_SHARE_DAYS, MAX_SHARE_DAYS = 1, 365  # how long a share can be set to last

_write_lock = asyncio.Lock()  # one change to memories at a time
_cognee_lock = asyncio.Lock()  # held by the background worker while it changes Cognee
FORGET_GIVE_UP = 5  # stop retrying a Cognee removal after this many failures


RUN_SIZE = 3  # at most this many memories in one background run
# find_memory only returns passages at least this close in meaning to the question: the
# search model's cosine distance, where lower is closer. Measured with Memoria's model:
# good matches 0.13-0.22, loose but real ones 0.31-0.35, nonsense 0.43+, unrelated 0.49+.
# Change it with MEMORIA_SEARCH_MAX_DISTANCE.
SEARCH_MAX_DISTANCE = 0.40


class MemoriaError(ValueError):
    """A problem with what the agent asked for, explained in plain words."""


# ---------- Cognee, loaded on first use, and memory use ----------

def _engine():
    """Cognee, loading it (and Memoria's memory limits for it) the first time it's used."""
    global cognee
    if cognee is None:
        from setup_cognee import cognee as loaded
        cognee = loaded
        log_memory("after loading Cognee")
    return cognee


def memory_mb() -> int | None:
    """How much memory this process uses right now, in MB (None if unknown)."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:  # Linux (Railway)
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    if sys.platform == "win32":  # this laptop
        try:
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                            ("peak", ctypes.c_size_t), ("now", ctypes.c_size_t)] +                            [(f"x{i}", ctypes.c_size_t) for i in range(7)]
            kernel = ctypes.windll.kernel32
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            kernel.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE,
                                                       ctypes.POINTER(Counters), wintypes.DWORD]
            c = Counters()
            c.cb = ctypes.sizeof(c)
            if kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return c.now // (1024 * 1024)
        except (AttributeError, OSError):
            pass
    return None


def log_memory(when: str) -> None:
    """Write one line like "Memoria memory: 312 MB (after startup)" to the server log."""
    mb = memory_mb()
    if mb is not None:
        print(f"Memoria memory: {mb} MB ({when})", file=sys.stderr, flush=True)


def _free_memory() -> None:
    """Give back memory that a finished background run no longer needs."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:  # ask the C memory allocator to return freed memory to the system
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass


# ---------- small helpers ----------

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _log(agent_id: str, action: str, **details) -> None:
    STORE.mkdir(parents=True, exist_ok=True)
    entry = {"time": _now(), "agent": agent_id, "action": action, **details}
    with ACTIVITY_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def account_of(mem: dict) -> str:
    return mem.get("account", LOCAL)  # memories from before accounts existed are "local"


def dataset_for(account: str) -> str:
    """Each account's own Cognee dataset ("memoria" for this laptop's agents)."""
    return DATASET if account == LOCAL else f"{DATASET}-{account}"


def check_agent(agent_id: str, account: str = LOCAL) -> str:
    """Make sure the agent ID is valid and remember that this agent exists."""
    agent_id = (agent_id or "").strip().lower()
    if not AGENT_ID_PATTERN.match(agent_id) or not AGENT_ID_PATTERN.match(account or ""):
        raise MemoriaError(
            "agent_id must be 2-40 characters: lowercase letters, numbers and dashes "
            "(for example 'claude-code' or 'research-bot')."
        )
    _touch_agent(identity.principal(account, agent_id))
    return agent_id


SEEN_EVERY = 60  # seconds: record "agent last seen" at most this often per agent
_last_seen: dict[str, float] = {}


def _touch_agent(principal: str) -> None:
    """Remember the agent exists and when it was last seen, but write to the database at
    most once a minute per agent, not on every request."""
    now = time.monotonic()
    if now - _last_seen.get(principal, -SEEN_EVERY) >= SEEN_EVERY:
        db.touch_agent(principal, _now())
        _last_seen[principal] = now


PROJECT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
DEFAULT_PROJECT = db.DEFAULT_PROJECT  # "default": where memories saved without a project go


def _check_project(project) -> str:
    """A project: a short slug (lowercase letters, numbers and dashes, 2-40 characters),
    e.g. a repo or product name. None or empty means "default"."""
    if project is None:
        return DEFAULT_PROJECT
    if not isinstance(project, str):
        raise MemoriaError("project must be text, e.g. \"memoria\" or \"my-app\".")
    project = _storable(project, "project").strip().lower()
    if not project:
        return DEFAULT_PROJECT
    if not PROJECT_PATTERN.match(project):
        raise MemoriaError("project must be 2 to 40 lowercase letters, numbers and dashes, "
                           "starting with a letter or number, e.g. \"memoria\" or \"my-app\".")
    return project


def _project_filter(project) -> str | None:
    """A project to filter by, or None (every project) when it's left out."""
    if project is None or (isinstance(project, str) and not project.strip()):
        return None
    return _check_project(project)


def _in_project(mem: dict, project: str | None) -> bool:
    """True if the memory belongs to this project (None: any project). A named project
    also takes "default"-project memories whose topic is "project/<slug>" or under it,
    saved with that topic label before projects existed (see db.project_filter)."""
    if project is None:
        return True
    own = mem.get("project") or DEFAULT_PROJECT
    if own == project:
        return True
    if project == DEFAULT_PROJECT or own != DEFAULT_PROJECT:
        return False
    topic, label = (mem.get("topic") or "").lower(), f"project/{project}"
    return topic == label or topic.startswith(label + "/")


# ---------- word-search-only topics ----------
#
# Each account can list topic prefixes whose memories are never sent to Cognee: no add,
# update or graph-building run, so Google Gemini (which builds the graph) never sees their
# text. They're kept in Memoria's database like any memory and found by word search only.
# A prefix matches that topic and everything under it, like list_memories' topic filter:
# "sigil" matches "sigil" and "sigil/receipts", not "sigilvault" or "mysigil".

WORD_SEARCH_MAX = 50  # prefixes per account


def _topic_key(topic) -> str:
    """A topic as it's matched against prefixes: lowercase, no surrounding spaces or
    trailing slashes."""
    return str(topic or "").strip().lower().rstrip("/").strip()


def _check_word_search_prefix(prefix) -> str:
    if not isinstance(prefix, str):
        raise MemoriaError("Each word-search-only topic must be text, e.g. \"sigil\".")
    prefix = _topic_key(_storable(prefix, "topic"))
    if not prefix:
        raise MemoriaError("A word-search-only topic can't be empty.")
    if len(prefix) > MAX_LENGTHS["topic"]:
        raise MemoriaError(f"A word-search-only topic can be {MAX_LENGTHS['topic']} characters "
                           "at most.")
    return prefix


def _under_prefixes(topic, prefixes) -> bool:
    topic = _topic_key(topic)
    return any(topic == p or topic.startswith(p + "/") for p in prefixes)


def topic_is_word_search_only(account: str, topic, prefixes=None) -> bool:
    """True if this topic is on the account's word-search-only list (database work: call
    it from a worker thread, or pass the account's prefixes)."""
    if prefixes is None:
        prefixes = db.word_search_topics(account)
    return _under_prefixes(topic, prefixes)


def _flag_word_search(mems: list[dict], account: str) -> None:
    """Note on each memory whether it's word-search-only, for _public (one lookup)."""
    prefixes = db.word_search_topics(account)
    for mem in mems:
        mem["word_search_only"] = _under_prefixes(mem.get("topic"), prefixes)


def _check_confidence(confidence: str) -> str:
    confidence = (confidence or "").strip().lower()
    if confidence not in CONFIDENCE_LEVELS:
        raise MemoriaError("confidence must be 'low', 'medium' or 'high'.")
    return confidence


def _check_sharing(visibility: str, shared_with, owner: str) -> tuple[str, list[str]]:
    """Check a visibility setting and clean up the list of agents it is shared with."""
    visibility = (visibility or "").strip().lower()
    if visibility not in VISIBILITY_LEVELS:
        raise MemoriaError("visibility must be 'private' or 'shared'.")
    if visibility == "private":
        return "private", []
    if isinstance(shared_with, str):  # allow "trader, analyst" as well as a list
        shared_with = shared_with.split(",")
    if len(shared_with or []) > MAX_SHARED_WITH:
        raise MemoriaError(f"A memory can be shared with {MAX_SHARED_WITH} agents at most.")
    readers = []
    for agent in shared_with or []:
        agent = _storable(agent, "shared_with").strip().lower()
        if not AGENT_ID_PATTERN.match(agent):
            raise MemoriaError(f"'{agent}' is not a valid agent ID in shared_with.")
        if agent != owner and agent not in readers:
            readers.append(agent)
    if not readers:
        raise MemoriaError(
            "A shared memory needs at least one other agent ID in shared_with, "
            "e.g. [\"trader\"]. Use visibility 'private' to keep it to yourself."
        )
    return "shared", readers


def can_see(mem: dict, agent_id: str, account: str = LOCAL) -> bool:
    """True if this agent (of this account) is allowed to read the memory."""
    if account_of(mem) != account:  # never across accounts
        return False
    if mem["agent_id"] == agent_id:
        return True
    return (mem.get("visibility") == "shared" and agent_id in mem.get("shared_with", [])
            and not share_expired(mem))


def share_expired(mem: dict) -> bool:
    """True once a share's expiry time has passed (shares without one never expire)."""
    ends = mem.get("share_expires_at")
    return bool(ends) and datetime.fromisoformat(ends) <= datetime.now(timezone.utc)


def _check_expiry(expires_in_days) -> str | None:
    """The UTC time a share ends, from a number of days (None: it never ends)."""
    if expires_in_days is None:
        return None
    if isinstance(expires_in_days, float) and expires_in_days.is_integer():
        expires_in_days = int(expires_in_days)
    if (isinstance(expires_in_days, bool) or not isinstance(expires_in_days, int)
            or not MIN_SHARE_DAYS <= expires_in_days <= MAX_SHARE_DAYS):
        raise MemoriaError(f"expires_in_days must be a whole number from {MIN_SHARE_DAYS} "
                           f"to {MAX_SHARE_DAYS}, or left out so the share never expires.")
    ends = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=expires_in_days)
    return ends.isoformat()


def _storable(value: str, name: str) -> str:
    """Refuse text that can't be stored as UTF-8 (such as a lone surrogate character),
    before anything is charged or written, instead of failing halfway through a save."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise MemoriaError(f"{name} contains characters that can't be stored (such as a lone "
                           "surrogate). Remove them and try again.") from None
    return value


def _require(value: str, name: str) -> str:
    value = _storable((value or "").strip(), name)
    if not value:
        raise MemoriaError(f"{name} can't be empty.")
    longest = MAX_LENGTHS.get(name, 10_000)
    if len(value) > longest:
        raise MemoriaError(f"{name} is too long ({longest:,} characters at most).")
    return value


def _use_quota(account: str, new_memory: bool) -> None:
    """Spam protection for developer accounts: refuse writes over the account's limits.

    Call while holding _write_lock. This laptop's own agents have no limits.
    """
    limit = accounts.limits(account)
    if limit is None:
        return
    if new_memory and db.count_memories(account) >= limit["max_memories"]:
        raise MemoriaError(f"This account has reached its limit of {limit['max_memories']:,} "
                           "memories. Delete some, or ask the host for a higher limit.")
    if not db.use_write(account, _now()[:10], limit["writes_per_day"]):
        raise MemoriaError(f"This account has used its {limit['writes_per_day']:,} saves and "
                           "updates for today. The limit resets at midnight (UTC).")


def _as_text(mem: dict) -> str:
    """The text Cognee stores and searches. The labels are written into it too."""
    lines = [
        f"Memoria memory {mem['id']}",
        f"Topic: {mem['topic']}",
        f"Saved by agent: {mem['agent_id']} on {mem['created_at']}",
    ]
    if (mem.get("project") or DEFAULT_PROJECT) != DEFAULT_PROJECT:
        lines.insert(2, f"Project: {mem['project']}")
    if mem.get("updated_at"):
        lines.append(f"Last updated by agent: {mem['updated_by']} on {mem['updated_at']}")
    lines += [
        f"Confidence: {mem['confidence']}",
        "",
        f"Note: {mem['note']}",
        f"Reason: {mem['reason']}",
    ]
    return "\n".join(lines)


SAVE_ATTEMPTS = 5


def _new_memory_id() -> str:
    """A new memory ID: "mem-" and 32 hex characters (128 random bits).
    Memories saved before this have shorter IDs ("mem-" and 8), which still work."""
    return "mem-" + secrets.token_hex(16)


NO_SOURCE = "no source"
MAX_SOURCE = 500


VALID_UNTIL_MAX = timedelta(days=5 * 365 + 2)  # an end date can be up to 5 years ahead


def _check_valid_until(valid_until) -> str | None:
    """An optional end date, as UTC text (e.g. "2026-12-05T18:00:00+00:00"). None if empty.

    Takes a date ("2026-12-05": the end of that day, UTC) or a date and time
    ("2026-12-05T18:00:00Z"; without a time zone it's taken as UTC). It must be in the
    future and no more than 5 years ahead.
    """
    if valid_until is None or (isinstance(valid_until, str) and not valid_until.strip()):
        return None
    hint = ('valid_until must be a date in UTC, e.g. "2026-12-05" or "2026-12-05T18:00:00Z"')
    if not isinstance(valid_until, str) or len(valid_until) > 40:
        raise MemoriaError(hint + ".")
    text = _storable(valid_until, "valid_until").strip()
    try:
        if len(text) == 10:  # a date alone: the end of that day
            ends = datetime.fromisoformat(text).replace(hour=23, minute=59, second=59)
        else:
            ends = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise MemoriaError(hint + ".") from None
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=timezone.utc)
    ends = ends.astimezone(timezone.utc).replace(microsecond=0)
    now = datetime.now(timezone.utc)
    if ends <= now:
        raise MemoriaError("valid_until must be in the future.")
    if ends > now + VALID_UNTIL_MAX:
        raise MemoriaError("valid_until can be at most 5 years ahead.")
    return ends.isoformat()


def is_stale(mem: dict) -> bool:
    """True once a memory's end date has passed (memories without one never go stale)."""
    ends = mem.get("valid_until")
    return bool(ends) and datetime.fromisoformat(ends) <= datetime.now(timezone.utc)


def _check_source(source) -> str | None:
    """An optional source: a URL, transaction hash, file name or short note. None if empty."""
    if source is None:
        return None
    if not isinstance(source, str):
        raise MemoriaError("source must be text, e.g. a URL, a transaction hash or a file name.")
    source = " ".join(_storable(source, "source").split())  # one line, no stray spaces
    if len(source) > MAX_SOURCE:
        raise MemoriaError(f"source can be {MAX_SOURCE} characters at most.")
    return source or None


# ---------- the secret guard ----------
# Saves and updates refuse text that holds a private key, seed phrase or API key. With
# MEMORIA_SECRET_GUARD=warn they save it instead, with the secret replaced by [REDACTED].
# The rules match memoria-agent's src/scrub.js. Transaction hashes and wallet addresses
# (0x + 40 hex) are allowed. A secret's value is never put in a message or a log: only the
# rule that found it and where it starts.

REDACTED = "[REDACTED]"
_B58 = "1-9A-HJ-NP-Za-km-z"  # base58: no 0, O, I or l
_BYTE = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

# (name, pattern, group): the group is the part that is the secret (0: the whole match).
_SECRET_RULES = [
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----"), 0),
    ("Memoria key", re.compile(r"\bmem_[A-Za-z0-9][A-Za-z0-9_-]{14,}"), 0),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}"), 0),
    ("sk- API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), 0),
    ("Stripe key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), 0),
    # (a token with a digit in it, so "Bearer authentication" is still fine to write)
    ("Bearer token", re.compile(r"\bBearer\s+((?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,})", re.I), 1),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("AWS secret key", re.compile(r"aws_secret_access_key\s*[=:]\s*[\"']?([A-Za-z0-9/+=]{40})", re.I), 1),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), 0),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), 0),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}"), 0),
    ("Slack token", re.compile(r"\bxox[abposre]-[A-Za-z0-9-]{10,}"), 0),
    ("Slack webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+"), 0),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), 0),
    ("Google OAuth token", re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}"), 0),
    ("Google client secret", re.compile(r"\bGOCSPX-[0-9A-Za-z_-]{20,}"), 0),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), 0),
    # (a value with a digit or symbol in it, so "password: required" is still fine to write)
    ("password or API key", re.compile(
        r"\b(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|password|passwd)"
        r"\s*[=:]\s*[\"']?((?=[^\s\"',;]*[^A-Za-z\s\"',;])[^\s\"',;]{8,})", re.I), 1),
    ("Solana private key", re.compile(rf"\[\s*(?:{_BYTE}\s*,\s*){{63}}{_BYTE}\s*\]"), 0),
    ("Solana private key", re.compile(rf"(?<![{_B58}])[{_B58}]{{86,90}}(?![{_B58}])"), 0),
    ("Bitcoin WIF private key", re.compile(
        rf"(?<![{_B58}])(?:5[{_B58}]{{50}}|[KL][{_B58}]{{51}})(?![{_B58}])"), 0),
    ("Resend key", re.compile(r"\bre_[A-Za-z0-9_-]{20,}"), 0),
]
# EVM private keys: 0x + 64 hex, or 64 hex on their own (never 40-hex addresses)...
_HEX64 = re.compile(r"(?<![0-9A-Za-z_])(?:0x)?[0-9a-fA-F]{64}(?![0-9A-Za-z_])")
# ...except transaction hashes: tx, txn, hash or transaction within the 5 words before it.
_TX_WORD = re.compile(r"^(?:tx|txn|txs|txns|hash|hashes|transaction|transactions)$", re.I)
_WORD_PART = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")  # "tx_hash", "txHash": tx + hash
# A name with key/secret/seed/mnemonic/private in it, set to 32+ random-looking characters.
_NAMED = re.compile(r"\b[A-Za-z0-9_.-]*(?:key|secret|seed|mnemonic|private)[A-Za-z0-9_.-]*"
                    r"[\"']?\s*[=:]\s*[\"']?([^\s\"',;]{32,})", re.I)
_SEED_WORD = re.compile(r"^[^A-Za-z]*([a-z]+)[^A-Za-z]*$")
SEED_MIN_WORDS = 12
_bip39 = None


def _bip39_words() -> frozenset:
    """The BIP-39 English word list (2048 words), as shipped with eth-account."""
    global _bip39
    if _bip39 is None:
        from importlib.resources import files
        text = (files("eth_account") / "hdaccount" / "wordlist" / "english.txt").read_text("utf-8")
        _bip39 = frozenset(w.strip() for w in text.splitlines() if w.strip())
    return _bip39


def _is_transaction_hash(text: str, start: int) -> bool:
    words = text[:start].split()[-5:]
    return any(_TX_WORD.match(part) for w in words for part in _WORD_PART.findall(w))


def _looks_random(value: str) -> bool:
    if re.match(r"https?://", value, re.I):
        return False
    kinds = sum(bool(re.search(p, value)) for p in ("[a-z]", "[A-Z]", "[0-9]"))
    return kinds >= 2 and len(set(value)) >= 12


def _seed_phrases(text: str):
    """(start, end) of each run of 12+ lowercase BIP-39 words in a row. Punctuation around a
    word doesn't break a run ("abandon, ability, ... zoo."); any other word does."""
    words, run = _bip39_words(), []
    for m in re.finditer(r"\S+", text):
        w = _SEED_WORD.match(m.group())
        if w and w.group(1) in words:
            start = m.start() + m.group().index(w.group(1))
            run.append((start, start + len(w.group(1))))
            continue
        if len(run) >= SEED_MIN_WORDS:
            yield run[0][0], run[-1][1]
        run = []
    if len(run) >= SEED_MIN_WORDS:
        yield run[0][0], run[-1][1]


def find_secrets(text: str, tx_hashes_ok: bool = False) -> list[tuple[str, int, int]]:
    """Every secret in the text, as (rule name, start, end), in order, not overlapping.
    tx_hashes_ok: count every 0x + 64 hex as a transaction hash (for the source field)."""
    if not isinstance(text, str) or not text:
        return []
    found = [(name, m.start(group), m.end(group))
             for name, pattern, group in _SECRET_RULES for m in pattern.finditer(text)]
    for m in _HEX64.finditer(text):
        if not ((tx_hashes_ok and m.group().startswith("0x"))
                or _is_transaction_hash(text, m.start())):
            found.append(("EVM private key", m.start(), m.end()))
    found += [("secret value", m.start(1), m.end(1))
              for m in _NAMED.finditer(text) if _looks_random(m.group(1))]
    found += [("seed phrase", start, end) for start, end in _seed_phrases(text)]
    spans = []
    for name, start, end in sorted(found, key=lambda f: (f[1], -f[2])):
        if spans and start < spans[-1][2]:  # inside (or overlapping) one already found
            spans[-1] = (spans[-1][0], spans[-1][1], max(end, spans[-1][2]))
        else:
            spans.append((name, start, end))
    return spans


def secret_guard_mode() -> str:
    """MEMORIA_SECRET_GUARD: "refuse" (the default) or "warn". Anything else means refuse."""
    mode = os.environ.get("MEMORIA_SECRET_GUARD", "").strip().lower()
    return "warn" if mode == "warn" else "refuse"


def _secret_message(name: str, field: str, start: int) -> str:
    return f"{field} holds what looks like a secret ({name}, at character {start + 1:,})"


def check_secrets(fields: dict) -> None:
    """Refuse (MemoriaError) if any field holds a secret, naming the rule and where it
    starts, never the value. fields: {field name: text}."""
    for field, text in fields.items():
        spans = find_secrets(text, tx_hashes_ok=field == "source")
        if spans:
            name, start, _ = spans[0]
            raise MemoriaError(
                _secret_message(name, field, start) + ", so nothing was saved. Remove it and "
                "try again: never save private keys, seed phrases, API keys or passwords.")


def _guard_secrets(fields: dict) -> tuple[dict, str | None]:
    """Apply MEMORIA_SECRET_GUARD to the fields of a save or update. Refuse mode raises
    MemoriaError; warn mode returns the fields with each secret replaced by [REDACTED],
    plus a warning for the agent (None if there was nothing to redact)."""
    if secret_guard_mode() == "refuse":
        check_secrets(fields)
        return fields, None
    found, out = [], dict(fields)
    for field, text in fields.items():
        spans = find_secrets(text, tx_hashes_ok=field == "source")
        for _, start, end in reversed(spans):
            text = text[:start] + REDACTED + text[end:]
        if spans:
            out[field] = text
            found.append(_secret_message(spans[0][0], field, spans[0][1]))
    if not found:
        return fields, None
    return out, ("; ".join(found) + f". It was saved with each secret replaced by {REDACTED}. "
                 "Never save private keys, seed phrases, API keys or passwords.")


def _redacted(text: str, field: str) -> str:
    for _, start, end in reversed(find_secrets(text, tx_hashes_ok=field == "source")):
        text = text[:start] + REDACTED + text[end:]
    return text


def _memory_texts(mem: dict):
    """(field, text) for every text of an exported memory, its earlier versions included."""
    for field in ("note", "reason", "topic", "source"):
        if isinstance(mem.get(field), str):
            yield field, mem[field]
    history = mem.get("history")
    for number, old in enumerate(history if isinstance(history, list) else [], 1):
        for field in ("note", "reason", "topic"):
            if isinstance(old, dict) and isinstance(old.get(field), str):
                yield f"history {number} {field}", old[field]


def _secrets_in_memory(mem: dict) -> list[str]:
    """Which of a memory's texts hold a secret, by rule and position (never the value)."""
    found = []
    for field, text in _memory_texts(mem):
        spans = find_secrets(text, tx_hashes_ok=field == "source")
        if spans:
            found.append(_secret_message(spans[0][0], field, spans[0][1]))
    return found


def _redact_memory(mem: dict) -> list[str]:
    """Replace every secret in this (restored copy of a) memory with [REDACTED], its
    earlier versions included. Returns what was found, as _secrets_in_memory does."""
    found = _secrets_in_memory(mem)
    if found:
        for field in ("note", "reason", "topic", "source"):
            if isinstance(mem.get(field), str):
                mem[field] = _redacted(mem[field], field)
        if isinstance(mem.get("history"), list):
            mem["history"] = [
                {**old, **{f: _redacted(old[f], f) for f in ("note", "reason", "topic")
                           if isinstance(old.get(f), str)}} if isinstance(old, dict) else old
                for old in mem["history"]]
    return found


def _memory_label(mem: dict, number: int) -> str:
    mid = mem.get("id")  # (an ID that isn't the normal shape is never shown: it could be anything)
    return mid if isinstance(mid, str) and MEMORY_ID_SHAPE.match(mid) else f"memory {number}"


SECRETS_LISTED = 20  # a refused restore lists at most this many memories


def _check_export_secrets(parts: list) -> None:
    """Refuse the whole restore if any memory in any part holds a secret, listing which
    memories and which rule (never the value). Runs before anything is paid or restored."""
    found = []
    for part_number, part in enumerate(parts, 1):
        if isinstance(part, str):
            try:
                part = json.loads(part)
            except ValueError:
                continue  # (restoring it then says the file isn't valid JSON)
        memories = part.get("memories") if isinstance(part, dict) else None
        for number, mem in enumerate(memories if isinstance(memories, list) else [], 1):
            if isinstance(mem, dict):
                for why in _secrets_in_memory(mem):
                    where = f"part {part_number}, " if len(parts) > 1 else ""
                    found.append(f"{where}{_memory_label(mem, number)}: {why}")
    if found:
        listed = "; ".join(found[:SECRETS_LISTED]) + (
            f"; and {len(found) - SECRETS_LISTED} more" if len(found) > SECRETS_LISTED else "")
        raise MemoriaError(
            f"Nothing was restored, and no actions were used: {listed}. Memoria never stores "
            "private keys, seed phrases, API keys or passwords.")


SIGNED_FIELDS = ("id", "agent_id", "created_at", "topic", "confidence", "note", "reason",
                 "updated_at", "updated_by")


def _signed_content(mem: dict) -> bytes:
    """The exact bytes that get signed: the memory's content and authorship labels."""
    content = {field: mem.get(field) for field in SIGNED_FIELDS}
    if mem.get("source"):  # (left out when there is none, so older signatures still match)
        content["source"] = mem["source"]
    if mem.get("valid_until"):  # (likewise: only memories with an end date sign one)
        content["valid_until"] = mem["valid_until"]
    if (mem.get("project") or DEFAULT_PROJECT) != DEFAULT_PROJECT:  # (likewise: "default"
        content["project"] = mem["project"]  # is left out, so older signatures still match)
    if account_of(mem) != LOCAL:  # (left out for "local", so older signatures still match)
        content["account"] = account_of(mem)
    if mem.get("policy_link"):  # (likewise: only a decision linked to a policy signs one)
        content["policy"] = {name: mem["policy_link"][f"policy_{name}"] for name in
                             ("id", "version", "sha256", "signer", "valid_until")}
    return ("memoria-memory-v1|" + json.dumps(content, sort_keys=True, ensure_ascii=False,
                                              separators=(",", ":"))).encode("utf-8")


def _sign(mem: dict, agent_id: str) -> None:
    try:
        sig = identity.sign(agent_id, _signed_content(mem))
    except identity.IdentityError as e:
        raise MemoriaError(str(e)) from e
    sig["signed_at"] = _now()
    mem["signature"] = sig


def _verification(mem: dict) -> dict:
    """Check the memory's signature right now."""
    origin = mem.get("unverified_origin")
    if origin:  # restored from a file nobody on this server signed: never "verified"
        return {"verification": "NOT verified",
                "verification_detail": (
                    f"unverified origin: restored from a file signed by '{origin.get('signed_by')}', "
                    "which isn't an agent on this server, so who wrote it can't be checked"),
                "signed_by_author": False}
    expected = identity.principal(account_of(mem), mem.get("updated_by") or mem["agent_id"])
    ok, detail = identity.verify(_signed_content(mem), mem.get("signature"), expected)
    by_author = ok and (mem.get("updated_by") or mem["agent_id"]) == mem["agent_id"]
    if ok and not by_author:
        # Only possible for memories changed by a shared reader before that was blocked:
        # the signature is the editor's, so never present it as the author's.
        detail += (f", who changed it; '{mem['agent_id']}' saved the original but did NOT "
                   "sign this version")
    if ok:
        detail += ", including its source" if mem.get("source") else " (it has no source)"
    return {"verification": "verified" if ok else "NOT verified", "verification_detail": detail,
            "signed_by_author": by_author}


def _signer(mem: dict) -> tuple[dict, dict | None]:
    """Who signed this version, as results show it at the top, and the memory's wallet
    signature checked now (None if it has none).

    With a verified wallet signature the top-level "verification" and "signed_by" are the
    wallet's: its address, checkable by anyone without trusting Memoria. Memoria's own
    signature is then shown second, under "server_signature". Otherwise they are Memoria's
    signature, as before."""
    server = {**_verification(mem),
              "signed_by": (mem.get("signature") or {}).get("signed_by"),
              "public_key": (mem.get("signature") or {}).get("public_key")}
    wallet = walletsig.verification(mem) if mem.get("wallet_signature") else None
    if not wallet or wallet.get("verification") != "verified" or mem.get("unverified_origin"):
        return server, wallet
    signed_for = ((wallet.get("typed_data") or {}).get("message") or {}).get("agentId")
    detail = wallet["verification_detail"]
    if server["verification"] != "verified":
        detail += f"; Memoria's own signature is NOT verified ({server['verification_detail']})"
    return {"verification": "verified", "verification_detail": detail,
            "signed_by_author": (signed_for == mem["agent_id"]
                                 and (mem.get("updated_by") or mem["agent_id"]) == mem["agent_id"]),
            "signed_by": wallet["address"], "public_key": None,
            "server_signature": server}, wallet


def _public(mem: dict) -> dict:
    """What agents get back: the memory and its labels (not Cognee's internal IDs)."""
    signer, wallet = _signer(mem)
    return {
        **{k: signer[k] for k in ("verification", "verification_detail", "signed_by_author")},
        "memory_id": mem["id"],
        "account": account_of(mem),
        "topic": mem["topic"],
        "note": mem["note"],
        "reason": mem["reason"],
        # Where the claim came from, so readers can check it. "no source" means it can't be.
        "source": mem.get("source") or NO_SOURCE,
        "has_source": bool(mem.get("source")),
        # A source that is checkable proof, e.g. a Stuntman record link to a signed
        # practice trade: {"kind", "label", "url"}. Left out for an ordinary source.
        **({"proof": proofs.describe(mem.get("source"))} if proofs.kind_of(mem.get("source"))
           else {}),
        # "wallet" when the agent signed this version with its own wallet (walletsig.py),
        # which anyone can check against the wallet's address without trusting Memoria;
        # "server" when only Memoria signed it for the agent (as every memory before).
        "signature_type": "wallet" if mem.get("wallet_signature") else "server",
        **({"wallet_signature": wallet} if wallet else {}),
        "confidence": mem["confidence"],
        "saved_by": mem["agent_id"],
        "saved_at": mem["created_at"],
        "updated_by": mem.get("updated_by"),
        "updated_at": mem.get("updated_at"),
        "times_updated": len(mem.get("history", [])),
        "visibility": mem.get("visibility", "private"),
        "shared_with": mem.get("shared_with", []),
        # When (UTC) the agents in shared_with lose access. None: the share never expires.
        "share_expires_at": mem.get("share_expires_at"),
        # When (UTC) the memory itself goes stale, and whether it has. None: it never does.
        # A stale memory is kept and still readable, just ranked below fresh ones.
        "valid_until": mem.get("valid_until"),
        "project": mem.get("project") or DEFAULT_PROJECT,
        # True when the topic is on the account's word-search-only list: never sent to
        # Cognee or Gemini, found by word search only.
        "word_search_only": (mem["word_search_only"] if "word_search_only" in mem
                             else topic_is_word_search_only(account_of(mem), mem.get("topic"))),
        "stale": is_stale(mem),
        # The signed policy this decision follows, as it was when the decision was saved
        # (get_receipt has its proof). Left out for a memory without one.
        **({"policy": {**{f: mem["policy_link"][f] for f in POLICY_FIELDS},
                       "policy_status": "expired" if is_stale(
                           {"valid_until": mem["policy_link"]["policy_valid_until"]})
                       else "active"}} if mem.get("policy_link") else {}),
        # True while the background worker is still adding it to Cognee's search.
        "processing": bool(mem.get("needs_sync")),
        # For a memory loaded with restore_memories: the exported memory it came from.
        **({"restored_from": mem["restored_from"]} if mem.get("restored_from") else {}),
        # For a memory restored from a file signed by an agent not on this server: what the
        # file claimed (its signer and dates). Information only: none of it can be checked.
        **({"unverified_origin": mem["unverified_origin"]} if mem.get("unverified_origin")
           else {}),
        # The wallet's address when a verified wallet signature signed this version (then
        # Memoria's own signature is under server_signature), else Memoria's signer.
        "signed_by": signer["signed_by"],
        "public_key": signer["public_key"],
        **({"server_signature": signer["server_signature"]} if "server_signature" in signer
           else {}),
    }


# Set by a caller that needs to know whether a write actually started (server._charged:
# a save or update cancelled while still waiting for the lock wrote nothing, so its
# action is given back). _locked marks it the moment the writing thread starts.
write_started: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "write_started", default=None)


async def _locked(work):
    """Run a change to memories (`work`, in a worker thread) while holding _write_lock.

    The thread is its own task, awaited through asyncio.shield: if the request is
    cancelled, the lock is still held until the thread has finished writing, and only
    then is the cancellation passed on. Otherwise a retry sent straight after a cancel
    could run alongside the first write (making a duplicate, or getting past the
    account's limits), because a worker thread can't be stopped once it has started.
    """
    async with _write_lock:
        task = asyncio.ensure_future(asyncio.to_thread(work))
        marker = write_started.get()
        if marker is not None:
            marker["started"] = True  # from here on, the write may happen even if cancelled
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():  # (even if cancelled again while waiting)
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass
                except BaseException:  # its own error: the cancellation still wins
                    break
            if not task.cancelled():
                task.exception()  # (seen, so asyncio doesn't warn it was never retrieved)
            raise


# ---------- the actions ----------

_WALLET_AND_SECRET = ("This memory holds a secret, and a wallet-signed memory can't have it "
                      "replaced by [REDACTED] (that would break the wallet's signature). "
                      "Remove the secret, sign again and save.")


def _wallet_signature(given) -> dict | None:
    """The optional wallet_signature argument, checked for shape (walletsig.parse)."""
    try:
        return walletsig.parse(given)
    except walletsig.WalletSignatureError as e:
        raise MemoriaError(str(e)) from None


def _wallet_check(wallet: dict, message: dict, account: str, agent_id: str,
                  kind: str = "MemoriaMemory") -> dict:
    try:
        return walletsig.check(wallet, kind, message, account, agent_id)
    except walletsig.WalletSignatureError as e:
        raise MemoriaError(str(e)) from None


def _wallet_nonce(wallet: dict) -> None:
    try:
        walletsig.use_nonce(wallet)
    except walletsig.WalletSignatureError as e:
        raise MemoriaError(str(e)) from None


# ---------- decisions linked to a signed policy ----------

# What a decision's policy_link holds, besides the policy's receipt ("policy_receipt").
POLICY_FIELDS = ("policy_id", "policy_version", "policy_sha256", "policy_signer",
                 "policy_valid_until")
POLICY_SOURCE = "memoria-policy:"  # + the policy's ID: a wallet-signed decision's source


def _policy_link(policy_id, agent_id: str, account: str) -> dict:
    """Check the policy a new decision follows, and what the decision stores about it: which
    version (its number and hash), the wallet that signed it, its end date and its receipt,
    which still proves the policy once it's updated or deleted. Call while holding the
    write lock, before anything is used or written."""
    if not isinstance(policy_id, str) or not MEMORY_ID_SHAPE.fullmatch(policy_id):
        raise MemoriaError("policy_id must be a memory ID, like 'mem-' and 32 lowercase hex "
                           "characters.")
    policy = db.get_memory(policy_id)
    if policy is None or not can_see(policy, agent_id, account):  # (never says which)
        raise MemoriaError(f"No policy with ID '{policy_id}' that you can read.")
    wallet = walletsig.verification(policy)
    if wallet is None:
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: its current "
                           "version isn't signed by a wallet (save it with wallet_signature).")
    if policy.get("unverified_origin"):
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: it's of "
                           "unverified origin.")
    if wallet["verification"] != "verified":
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: its wallet "
                           f"signature is NOT verified ({wallet['verification_detail']}).")
    if not policy.get("valid_until"):
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: it has no "
                           "valid_until end date.")
    if is_stale(policy):
        raise MemoriaError(f"The policy '{policy_id}' expired at {policy['valid_until']} (UTC).")
    if policy.get("policy_link"):
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: it follows a "
                           "policy itself.")
    version, content = len(policy.get("history") or []) + 1, _signed_content(policy)
    receipt = anchors.receipt(policy_id, version, content, policy.get("signature"),
                              policy["wallet_signature"])
    # The decision's receipt is only worth something if the policy's own proof checks out
    # offline (e.g. a restored copy's wallet signature names the agent it was copied from).
    result = receipts.verify_receipt(receipt, check_chain=False)
    if not result["ok"]:
        failed = "; ".join(c["detail"] for c in result["checks"] if not c["ok"])
        raise MemoriaError(f"Memory '{policy_id}' can't be used as a policy: its receipt "
                           f"doesn't check out ({failed}).")
    return {"policy_id": policy_id, "policy_version": version,
            "policy_sha256": sha256(content).hexdigest(),
            "policy_signer": wallet["address"].lower(),
            "policy_valid_until": policy["valid_until"], "policy_receipt": receipt}


def _policy_source(mem: dict) -> None:
    """A wallet signs a memory's source but not its policy_link, so a wallet-signed decision
    must name its policy there: then the wallet is committed to the policy too."""
    wanted = POLICY_SOURCE + mem["policy_link"]["policy_id"]
    if mem.get("source") != wanted:
        raise MemoriaError(f"A wallet-signed decision that follows a policy must have source "
                           f"exactly '{wanted}', so the wallet signs which policy it follows.")


def _policy_link_ok(link) -> bool:
    """True if an exported memory's policy_link has the shape _policy_link makes, and its
    receipt is of that same policy version."""
    if not isinstance(link, dict) or set(link) != {*POLICY_FIELDS, "policy_receipt"}:
        return False
    policy_id, version, digest, signer, valid_until = (link[f] for f in POLICY_FIELDS)
    receipt = link["policy_receipt"]
    try:
        _when(valid_until)
        return (MEMORY_ID_SHAPE.fullmatch(policy_id) is not None
                and type(version) is int and version >= 1
                and re.fullmatch(r"0x[0-9a-f]{40}", signer) is not None
                and receipt["type"] == receipts.RECEIPT_TYPE
                and (receipt["memory_id"], receipt["version"]) == (policy_id, version)
                and sha256(receipt["signed_content"].encode("utf-8")).hexdigest() == digest
                == receipt["content_sha256"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _receipt_policy(link: dict) -> dict:
    """The "policy" part of a decision's receipt: the link, and the policy's receipt as
    stored, with its proof and on-chain transaction as they are now."""
    receipt = link["policy_receipt"]
    now = anchors.receipt(link["policy_id"], link["policy_version"],
                          receipt["signed_content"].encode("utf-8"),
                          receipt.get("server_signature"), receipt.get("wallet_signature"))
    if now["leaf"]:  # (its change is still recorded; if not, the stored receipt stays as it is)
        receipt = {**receipt, **{k: now[k] for k in ("leaf", "anchor", "status",
                                                     "status_detail")}}
    return {**{f: link[f] for f in POLICY_FIELDS}, "receipt": receipt}


async def save_memory(agent_id: str, note: str, reason: str, topic: str,
                      confidence: str = "medium", visibility: str = "private",
                      shared_with: list[str] | None = None, account: str = LOCAL,
                      source: str | None = None, valid_until: str | None = None,
                      project: str | None = None, wallet_signature=None,
                      policy_id: str | None = None) -> dict:
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    who = identity.principal(account, agent_id)
    wallet = _wallet_signature(wallet_signature)
    if isinstance(policy_id, str) and not policy_id.strip():
        policy_id = None  # (empty: no policy)
    visibility, shared_with = _check_sharing(visibility, shared_with, agent_id)
    source = _check_source(source)
    valid_until = _check_valid_until(valid_until)
    project = _check_project(project)  # (left out: "default")
    fields, secret_warning = _guard_secrets({  # (before signing, and before any write)
        "note": _require(note, "note"), "reason": _require(reason, "reason"),
        "topic": _require(topic, "topic"), "source": source})
    if visibility == "shared":  # a shared trading memory needs a graduated agent (stuntman.py)
        await stuntman.require_graduation(account, agent_id, fields["topic"])
    mem = {
        "id": _new_memory_id(),
        "account": account,
        "agent_id": agent_id,
        "created_at": _now(),
        "topic": _require(fields["topic"], "topic"),  # (still short enough once redacted)
        "confidence": _check_confidence(confidence),
        "note": _require(fields["note"], "note"),
        "reason": _require(fields["reason"], "reason"),
        "source": _check_source(fields["source"]),
        **({"valid_until": valid_until} if valid_until else {}),
        "project": project,
        "history": [],
        "visibility": visibility,
        "shared_with": shared_with,
    }
    if wallet and secret_warning:
        raise MemoriaError(_WALLET_AND_SECRET)
    _sign(mem, who)  # prove this agent wrote it
    def in_database():  # (run in a worker thread, so other requests aren't held up)
        if policy_id is not None:  # (before the nonce and quota: a refused link uses nothing)
            mem["policy_link"] = _policy_link(policy_id, agent_id, account)
            if wallet:
                _policy_source(mem)
            _sign(mem, who)  # the policy is part of what's signed
        if wallet:  # (before the quota: a refused signature uses nothing)
            mem["wallet_signature"] = _wallet_check(wallet, walletsig.memory_message(
                mem, wallet["signed_at"], wallet["nonce"]), account, agent_id)
            _wallet_nonce(wallet)
        _use_quota(account, new_memory=True)
        mem["word_search_only"] = topic_is_word_search_only(account, mem["topic"])
        if not mem["word_search_only"]:
            _mark_changed(mem)  # the background worker adds it to Cognee
        # Never replace an existing memory (of any account). An ID that is already
        # taken just gets a new one; with 128 random bits that should never happen.
        for _ in range(SAVE_ATTEMPTS):
            if db.add_memory(mem):
                break
            mem["id"] = _new_memory_id()
            _sign(mem, who)  # the ID is part of what's signed
        else:
            raise MemoriaError("Could not save the memory just now. Please try again.")
        leaf = anchors.record("version", mem, _signed_content(mem))  # (only when it's on)
        recorded["receipt"] = _save_receipt(mem, leaf)
    recorded = {}
    await _locked(in_database)
    _log(who, "save", memory_id=mem["id"], topic=mem["topic"])
    _kick()
    out = _public(mem)
    out["receipt"] = recorded.get("receipt")
    if secret_warning:
        out["secret_warning"] = secret_warning
    return out


async def find_memory(agent_id: str, query: str, topic: str | None = None,
                      saved_by: str | None = None, limit: int = 5,
                      account: str = LOCAL, outcome: str | None = None,
                      project: str | None = None) -> list[dict]:
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    outcome = _check_outcome_filter(outcome)
    query = _require(query, "query")
    project = _project_filter(project)  # (left out: every project)
    limit = max(1, min(int(limit or 5), 20))
    _log(identity.principal(account, agent_id), "find", query=query, topic=topic, saved_by=saved_by,
         **({"project": project} if project else {}))
    _kick()  # finish any work left over from before Memoria was restarted

    def wanted(mem: dict) -> bool:
        if not can_see(mem, agent_id, account):  # never show memories this agent isn't allowed to read
            return False
        if topic and topic.strip().lower() not in mem["topic"].lower():
            return False
        if saved_by and saved_by.strip().lower() != mem["agent_id"]:
            return False
        return _in_project(mem, project)

    # 1. Ask Cognee for the stored passages closest in meaning to the question.
    #    (If none of this account's memories are in Cognee yet, there's nothing to search.)
    chunks: list[dict] = []

    def before_searching():
        # Note which memories are still being processed NOW: if one finishes while the
        # search runs, it's still found by its words (step 2) instead of slipping through.
        waiting = [mem["id"] for mem in db.visible_memories(account, agent_id, waiting=True,
                                                            topic=topic, saved_by=saved_by,
                                                            project=project)]
        return db.has_searchable(account), waiting
    searchable, waiting_at_start = await asyncio.to_thread(before_searching)
    if searchable:
        from cognee import SearchType
        results = await _engine().search(
            query, query_type=SearchType.CHUNKS, datasets=[dataset_for(account)],
            top_k=max(50, limit * 10)
        )
        chunks = [c for c in _chunks(results) if _close_enough(c)]
    # The rest is database work and signature checks: do it in a worker thread, so other
    # requests aren't held up while it runs.
    results = await asyncio.to_thread(_find_in_database, chunks, wanted, query, agent_id,
                                      account, topic, saved_by, limit, outcome,
                                      waiting_at_start, project)
    # Memories from agents with a Stuntman graduation come first, then from Stuntman-ready
    # agents, then the rest; each group keeps its order (stuntman.py). If Stuntman can't
    # be reached in time, the order stays as it is.
    trust = await stuntman.trust_for_agents(account, {r["saved_by"] for r in results})
    return stuntman.order_by_trust(results, trust)


def _find_in_database(chunks, wanted, query, agent_id, account, topic, saved_by, limit,
                      outcome, waiting_at_start=(), project=None) -> list[dict]:
    found: list[dict] = []
    distances: dict[str, float] = {}  # each found memory's closest passage (lower is closer)
    prefixes = db.word_search_topics(account)  # word-search-only topics (see above)
    if chunks:
        by_data_id = db.memories_by_data_id(account, [str(c.get("document_id")) for c in chunks])
        for chunk in chunks:
            mem = by_data_id.get(str(chunk.get("document_id")))
            if mem is None:  # fall back to the memory ID written in the text
                match = re.search(r"Memoria memory (mem-[0-9a-f]{8,32})", chunk.get("text", ""))
                mem = db.get_memory(match.group(1)) if match else None
            if mem and _under_prefixes(mem["topic"], prefixes):
                continue  # word-search-only (Cognee may not have forgotten it yet): steps 2-3
            if mem and mem not in found and wanted(mem):
                found.append(mem)
            if mem and wanted(mem):
                try:
                    distance = float(chunk["score"])
                except (KeyError, TypeError, ValueError):
                    continue  # no score: ranked by its place instead
                distances[mem["id"]] = min(distance, distances.get(mem["id"], distance))

    # 2. Memories still being processed aren't in Cognee's search yet (or only in their
    #    old version): find them by the words of the question instead.
    words = _words(query)
    waiting = db.visible_memories(account, agent_id, waiting=True, topic=topic,
                                  saved_by=saved_by, project=project)
    seen = {mem["id"] for mem in waiting}
    waiting += [mem for mem in (db.get_memory(i) for i in waiting_at_start if i not in seen)
                if mem]  # finished processing while the search ran
    # Word-search-only memories are never in Cognee's search: find them by words too.
    if prefixes:
        seen = {mem["id"] for mem in waiting}
        waiting += [mem for mem in db.visible_memories(account, agent_id, topic=topic,
                                                       saved_by=saved_by, project=project,
                                                       topic_prefixes=prefixes)
                    if mem["id"] not in seen]
    for mem in waiting:
        if mem not in found and wanted(mem) \
                and words & _words(f"{mem['topic']} {mem['note']} {mem['reason']}"):
            found.append(mem)

    # 3. If a topic or project was given, top up with the newest memories on that topic or
    #    in that project (the agent asked for it, so these aren't unrelated; the relevance
    #    threshold applies to the search in step 1).
    if (topic or project) and len(found) < limit:
        for mem in db.visible_memories(account, agent_id, topic=topic, saved_by=saved_by,
                                       limit=limit + len(found), project=project):
            if mem not in found and wanted(mem):
                found.append(mem)

    for mem in found:
        mem["word_search_only"] = _under_prefixes(mem.get("topic"), prefixes)
    summaries = _summaries(found)
    if outcome:
        found = [m for m in found if _latest_result(summaries[m["id"]]) == outcome]
    found = _ranked(found, summaries, distances, stale_lower=True)
    return [_with_outcomes(m, summaries[m["id"]]) for m in found[:limit]]


LIST_DEFAULT, LIST_MAX = 20, 100


async def list_memories(agent_id: str, topic: str | None = None, saved_by: str | None = None,
                        limit: int = LIST_DEFAULT, account: str = LOCAL,
                        outcome: str | None = None, project: str | None = None) -> list[dict]:
    """The memories this agent may read (its own, plus ones shared with it), newest first.

    topic matches that topic and everything under it ("customers/" or "customers" also
    finds "customers/acme"). Uses the same permission check as find_memory.
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    topic = (topic or "").strip().strip("/") or None
    if topic and len(topic) > MAX_LENGTHS["topic"]:
        raise MemoriaError(f"topic can be {MAX_LENGTHS['topic']} characters at most.")
    try:
        limit = max(1, min(int(LIST_DEFAULT if limit is None else limit), LIST_MAX))
    except (TypeError, ValueError):
        raise MemoriaError(f"limit must be a number from 1 to {LIST_MAX}.") from None
    outcome = _check_outcome_filter(outcome)
    project = _project_filter(project)  # (left out: every project)
    _log(identity.principal(account, agent_id), "list", topic=topic, saved_by=saved_by,
         **({"outcome": outcome} if outcome else {}), **({"project": project} if project else {}))
    def in_database():  # (run in a worker thread, so other requests aren't held up)
        found = [m for m in db.visible_memories(account, agent_id, topic_under=topic,
                                                saved_by=saved_by, limit=limit,
                                                latest_outcome=outcome, project=project)
                 if can_see(m, agent_id, account)]
        _flag_word_search(found, account)
        summaries = _summaries(found)
        return [_with_outcomes(m, summaries[m["id"]]) for m in _ranked(found, summaries)]
    return await asyncio.to_thread(in_database)


# ---------- start_context: the memories to start a session with ----------
#
# A small pack picked from the memories this agent may read, using the same query and
# permission check as list_memories. Active signed policies always come first. Then each
# group below gets its places; places that are left over are filled from the groups in the
# same order, then with recent memories.

START_MAX_ITEMS = 15
START_MAX_CHARS = 24_000  # all the memories together, as JSON (about 6,000 tokens)
START_POOL = 100          # how many of each group's newest memories are looked at
START_PLACES = {"active_policy": START_MAX_ITEMS, "helped_before": 4, "high_confidence": 5, "recent_decision": 3,
                "shared_with_you": 3, "recent": 0}
DECISION_WORDS = re.compile(r"\b(decisions?|decided?|decides|chose|chosen|agreed)\b", re.I)


def _is_decision(mem: dict) -> bool:
    """Memories have no "decision" label, so go by what's there: the memory follows a
    signed policy, or its topic or note says something was decided."""
    return bool(mem.get("policy_link")
                or DECISION_WORDS.search(f"{mem['topic']}\n{mem['note']}"))


def _is_active_policy(mem: dict, agent_id: str, account: str) -> bool:
    """True if a decision could follow this memory as its policy now: the same check
    save_memory makes for policy_id (wallet signature verified, end date ahead, ...)."""
    try:
        _policy_link(mem["id"], agent_id, account)
        return True
    except MemoriaError:
        return False


def _helped(summary: dict) -> bool:
    """True if more agents recorded (with a valid signature) that it helped than failed."""
    return summary["_verified"]["success"] > summary["_verified"]["failure"]


async def start_context(agent_id: str, project: str | None = None,
                        account: str = LOCAL) -> dict:
    """The most important memories this agent may read, for the start of a session: active
    signed policies first, then ones that helped before, high-confidence facts, recent
    decisions and ones shared with it.

    With a project, policies in the default project are included too: they are the owner's
    general rules (the website's Sign a Policy page saves them there).

    Stale memories and expired shares are left out. At most START_MAX_ITEMS memories and
    START_MAX_CHARS characters; a memory that doesn't fit is left out, never cut short,
    so every note is exactly what was signed.
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    project = _project_filter(project)  # (left out: every project)

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        def newest(project=project, **only) -> list[dict]:
            return [m for m in db.visible_memories(account, agent_id, project=project,
                                                   fresh=True, limit=START_POOL, **only)
                    if can_see(m, agent_id, account) and not is_stale(m)]
        recent = newest()
        signed = newest(policies=True) + (newest(DEFAULT_PROJECT, policies=True)
                                          if project else [])
        policies = {m["id"]: m for m in signed}.values()  # (each one once)
        groups = {"active_policy": [m for m in policies
                                    if _is_active_policy(m, agent_id, account)],
                  "helped_before": newest(latest_outcome="success"),
                  "high_confidence": newest(confidence="high"),
                  "recent_decision": [m for m in recent if _is_decision(m)],
                  "shared_with_you": newest(from_others=True),
                  "recent": recent}
        known = {m["id"]: m for group in groups.values() for m in group}
        summaries = _summaries(list(known.values()))
        groups["helped_before"] = [m for m in groups["helped_before"]
                                   if _helped(summaries[m["id"]])]
        ids = {name: [m["id"] for m in _ranked(group, summaries)]
               for name, group in groups.items()}
        first = [i for name, places in START_PLACES.items() for i in ids[name][:places]]
        order = list(dict.fromkeys(first + [i for name in START_PLACES for i in ids[name]]))

        _flag_word_search(list(known.values()), account)
        picked, size = [], 0
        for memory_id in order:
            if len(picked) == START_MAX_ITEMS:
                break
            item = _with_outcomes(known[memory_id], summaries[memory_id])
            why = [name for name in START_PLACES if name != "recent" and memory_id in ids[name]]
            item["included_because"] = why or ["recent"]
            item_size = len(json.dumps(item, ensure_ascii=False))
            if size + item_size <= START_MAX_CHARS:  # (else a smaller one may still fit)
                picked.append(item)
                size += item_size
        return {"memories": picked, "count": len(picked),
                "more_available": len(picked) < len(order),
                "project": project, "generated_at": _now()}
    pack = await asyncio.to_thread(in_database)
    _log(identity.principal(account, agent_id), "start_context", memories=pack["count"],
         **({"project": project} if project else {}))
    return pack


async def list_projects(agent_id: str, account: str = LOCAL) -> dict:
    """The projects this agent can see (its own memories plus ones shared with it):
    "default" first, then the rest alphabetically."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    return {"projects": await asyncio.to_thread(db.projects_for, account, agent_id)}


async def list_word_search_topics(agent_id: str, account: str = LOCAL) -> dict:
    """The account's word-search-only topic prefixes (see above), alphabetically."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    return {"topics": await asyncio.to_thread(db.word_search_topics, account)}


async def set_word_search_topics(agent_id: str, action: str, topics, account: str = LOCAL) -> dict:
    """Change the account's word-search-only list: "add" or "remove" these prefixes, or
    "replace" the whole list with them. Every prefix is checked before anything changes.

    Memories whose topic is now on the list are taken out of Cognee (so Gemini never sees
    them again); memories that came off it are sent to Cognee again, as usual.
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    action = (action or "").strip().lower() if isinstance(action, str) else ""
    if action not in ("add", "remove", "replace"):
        raise MemoriaError('action must be "add", "remove" or "replace".')
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, list):
        raise MemoriaError('topics must be a list of topic prefixes, e.g. ["sigil"].')
    given = list(dict.fromkeys(_check_word_search_prefix(t) for t in topics))
    if action != "replace" and not given:
        raise MemoriaError("Give at least one topic prefix.")
    who = identity.principal(account, agent_id)

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        before = db.word_search_topics(account)
        if action == "add":
            after = sorted(set(before) | set(given))
        elif action == "remove":
            after = sorted(set(before) - set(given))
        else:
            after = sorted(given)
        if len(after) > WORD_SEARCH_MAX:
            raise MemoriaError(f"An account can have {WORD_SEARCH_MAX} word-search-only topics "
                               f"at most (this would make {len(after)}).")
        db.set_word_search_topics(account, after, by=agent_id, now=_now())
        changed = 0
        for mem in db.account_memories(account):
            now_only = _under_prefixes(mem["topic"], after)
            if now_only and (mem.get("data_id") or mem.get("needs_sync")):
                db.take_out_of_cognee(mem)  # Cognee forgets it; never sent again
                changed += 1
            elif not now_only and _under_prefixes(mem["topic"], before):
                _mark_changed(mem)  # off the list: the worker sends it to Cognee again
                db.put_memory(mem)
                changed += 1
        return before, after, changed
    before, after, changed = await _locked(in_database)
    _log(who, "word_search_topics", change=action, before=len(before), after=len(after),
         memories_changed=changed)
    if changed:
        _kick()
    return {"topics": after}


# ---------- outcomes: did a memory actually help? ----------

OUTCOME_RESULTS = ("success", "failure", "mixed")
OUTCOME_FILTERS = OUTCOME_RESULTS + ("none",)
MAX_OUTCOME_NOTE = 500
# Ranking: relevance decides the order; outcomes only nudge it. A memory's record is
#   (successes - failures) / (all its outcomes + OUTCOME_PRIOR)
# so a few outcomes count for little and many count for more: two successes are +0.4, ten
# +0.77, and it never reaches 1. A single outcome counts for nothing (OUTCOME_MIN): one
# success or failure, which may be luck, never moves a memory above a better match.
# Only outcomes whose signatures check out count.
# - find_memory: the record moves a memory's search distance (lower is closer) by at most
#   OUTCOME_DISTANCE, so outcomes reorder memories that match about equally well, but never
#   lift a lookalike over a clearly better match.
# - list_memories (and found memories without a search score): it moves a memory by at most
#   OUTCOME_PLACES places. On a tie, the more relevant (or newer) memory stays first.
# Memories with no outcomes don't move.
OUTCOME_PRIOR = 3
OUTCOME_MIN = 2
OUTCOME_DISTANCE = 0.04
OUTCOME_PLACES = 2.0
# A stale memory (past its end date) ranks below fresh ones that match about as well:
# more than the biggest outcome nudge, so a fresh memory of similar relevance wins.
STALE_DISTANCE = 0.06
STALE_PLACES = 3.0


def _outcome_content(outcome: dict) -> bytes:
    """The exact bytes that get signed for an outcome."""
    content = {f: outcome.get(f) for f in ("memory_id", "account", "agent_id", "result",
                                           "note", "recorded_at")}
    return ("memoria-outcome-v1|" + json.dumps(content, sort_keys=True, ensure_ascii=False,
                                               separators=(",", ":"))).encode("utf-8")


def _outcome_verified(outcome: dict) -> tuple[bool, str]:
    signer = identity.principal(outcome["account"], outcome["agent_id"])
    return identity.verify(_outcome_content(outcome), outcome.get("signature"), signer)


def _outcome_public(outcome: dict) -> dict:
    ok, detail = _outcome_verified(outcome)
    return {"result": outcome["result"], "note": outcome["note"], "agent": outcome["agent_id"],
            "recorded_at": outcome["recorded_at"],
            "verification": "verified" if ok else "NOT verified",
            "verification_detail": detail}


def _outcome_summary(outcomes: list[dict]) -> dict:
    """Counts by result, the latest outcome and whether every signature checked out."""
    shown = [_outcome_public(o) for o in outcomes]  # newest first
    counts = {r: sum(1 for o in shown if o["result"] == r) for r in OUTCOME_RESULTS}
    verified = {r: sum(1 for o in shown if o["result"] == r and o["verification"] == "verified")
                for r in OUTCOME_RESULTS}
    not_verified = sum(1 for o in shown if o["verification"] != "verified")
    return {**counts, "total": len(shown), "latest": shown[0] if shown else None,
            "signatures": ("none" if not shown else "all verified" if not not_verified
                           else f"{not_verified} NOT verified"),
            "_verified": verified}


def _summaries(memories: list[dict]) -> dict[str, dict]:
    by_memory = db.outcomes_for([m["id"] for m in memories])
    return {m["id"]: _outcome_summary(by_memory.get(m["id"], [])) for m in memories}


def _latest_result(summary: dict) -> str:
    return summary["latest"]["result"] if summary["latest"] else "none"


def _check_outcome_filter(outcome: str | None) -> str | None:
    outcome = (outcome or "").strip().lower() or None
    if outcome and outcome not in OUTCOME_FILTERS:
        raise MemoriaError("outcome must be 'success', 'failure', 'mixed' or 'none'.")
    return outcome


def _record(summary: dict) -> float:
    """How well a memory's outcomes went, from -1 to 1, weighed by how many there are."""
    good = summary["_verified"]
    total = good["success"] + good["failure"] + good["mixed"]
    if total < OUTCOME_MIN:
        return 0.0
    return (good["success"] - good["failure"]) / (total + OUTCOME_PRIOR)


def _ranked(memories: list[dict], summaries: dict[str, dict],
            distances: dict[str, float] | None = None, stale_lower: bool = False) -> list[dict]:
    """Nudge memories that helped up and ones that failed down, a little (see above).

    distances: each memory's search distance, for memories the search scored. Those come
    first, as they did before ranking; the others keep their places after them."""
    distances = distances or {}
    scored = [m for m in memories if m["id"] in distances]
    others = [m for m in memories if m["id"] not in distances]

    def by_distance(item):
        place, mem = item
        distance = distances[mem["id"]]
        stale = STALE_DISTANCE if stale_lower and is_stale(mem) else 0
        return (distance - OUTCOME_DISTANCE * _record(summaries[mem["id"]]) + stale,
                distance, place)

    def by_place(item):
        place, mem = item
        stale = STALE_PLACES if stale_lower and is_stale(mem) else 0
        return (place - OUTCOME_PLACES * _record(summaries[mem["id"]]) + stale, place)
    return ([mem for _, mem in sorted(enumerate(scored), key=by_distance)]
            + [mem for _, mem in sorted(enumerate(others), key=by_place)])


def _with_outcomes(mem: dict, summary: dict) -> dict:
    out = _public(mem)
    out["outcomes"] = {k: v for k, v in summary.items() if not k.startswith("_")}
    return out


def _readable(memory_id: str, agent_id: str, account: str, what: str) -> dict:
    """The memory, if this agent may read it. Never says whether a memory exists."""
    mem = db.get_memory(memory_id)
    if mem is None or not can_see(mem, agent_id, account):
        raise MemoriaError(f"You're not allowed to {what} memory '{memory_id}'.")
    return mem


async def record_outcome(agent_id: str, memory_id: str, result: str, note: str = "",
                         account: str = LOCAL) -> dict:
    """Record whether a memory helped. One outcome per agent per memory: recording again
    replaces this agent's earlier one. Any agent that may read the memory can do this."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    who = identity.principal(account, agent_id)
    memory_id = _require(memory_id, "memory_id")
    result = (result or "").strip().lower()
    if result not in OUTCOME_RESULTS:
        raise MemoriaError("result must be 'success', 'failure' or 'mixed'.")
    note = (note or "").strip()
    if len(note) > MAX_OUTCOME_NOTE:
        raise MemoriaError(f"note can be {MAX_OUTCOME_NOTE} characters at most.")
    def in_database():  # (run in a worker thread, so other requests aren't held up)
        _readable(memory_id, agent_id, account, "record an outcome for")
        previous = db.get_outcome(memory_id, agent_id)
        outcome = {"memory_id": memory_id, "account": account, "agent_id": agent_id,
                   "result": result, "note": note, "recorded_at": _now()}
        try:
            sig = identity.sign(who, _outcome_content(outcome))
        except identity.IdentityError as e:
            raise MemoriaError(str(e)) from e
        sig["signed_at"] = _now()
        outcome["signature"] = sig
        db.put_outcome(outcome)
        return previous, outcome
    previous, outcome = await _locked(in_database)
    _log(who, "outcome", memory_id=memory_id, result=result,
         **({"replaced": previous["result"]} if previous else {}))
    outcomes = await asyncio.to_thread(lambda: db.outcomes_for([memory_id]).get(memory_id, []))
    summary = _outcome_summary(outcomes)
    return {"memory_id": memory_id, "recorded": _outcome_public(outcome),
            "replaced": previous["result"] if previous else None,
            "outcomes": {k: v for k, v in summary.items() if not k.startswith("_")}}


async def get_outcomes(agent_id: str, memory_id: str, account: str = LOCAL) -> dict:
    """Every outcome recorded for a memory, newest first, each with its signature check."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    memory_id = _require(memory_id, "memory_id")
    def in_database():  # (run in a worker thread, so other requests aren't held up)
        _readable(memory_id, agent_id, account, "see the outcomes of")
        outcomes = db.outcomes_for([memory_id]).get(memory_id, [])
        summary = _outcome_summary(outcomes)
        return {"memory_id": memory_id,
                "summary": {k: v for k, v in summary.items() if not k.startswith("_")},
                "outcomes": [_outcome_public(o) for o in outcomes]}
    return await asyncio.to_thread(in_database)


def _max_distance() -> float:
    try:
        return float(os.environ.get("MEMORIA_SEARCH_MAX_DISTANCE", "") or SEARCH_MAX_DISTANCE)
    except ValueError:
        return SEARCH_MAX_DISTANCE


def _close_enough(chunk: dict) -> bool:
    """Is this passage close enough in meaning to the question? (Passages without a score
    are kept: only Cognee's vector search gives one.)"""
    score = chunk.get("score")
    try:
        return score is None or float(score) <= _max_distance()
    except (TypeError, ValueError):
        return True


def _chunks(results) -> list[dict]:
    """Cognee may wrap search results per dataset; flatten them into passages."""
    out = []
    for item in results or []:
        if isinstance(item, dict) and "search_result" in item:
            out += [c for c in item["search_result"] if isinstance(c, dict)]
        elif isinstance(item, dict):
            out.append(item)
    return out


def _words(text: str) -> set[str]:
    """The meaningful words in a text (3+ letters), for simple matching."""
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


async def update_memory(agent_id: str, memory_id: str, new_note: str, reason: str,
                        confidence: str | None = None, topic: str | None = None,
                        account: str = LOCAL, valid_until: str | None = None,
                        project: str | None = None, wallet_signature=None) -> dict:
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    who = identity.principal(account, agent_id)
    wallet = _wallet_signature(wallet_signature)
    memory_id = _require(memory_id, "memory_id")
    new_note = _require(new_note, "new_note")
    reason = _require(reason, "reason")
    # Check everything before _use_quota, so a refused update never uses up a daily write.
    if topic:
        topic = _require(topic, "topic")
    if confidence:
        confidence = _check_confidence(confidence)
    valid_until = _check_valid_until(valid_until)  # (left out: the end date stays as it is)
    project = None if project is None else _check_project(project)  # (left out: kept)
    fields, secret_warning = _guard_secrets(
        {"new_note": new_note, "reason": reason, **({"topic": topic} if topic else {})})
    new_note = _require(fields["new_note"], "new_note")
    reason = _require(fields["reason"], "reason")
    if topic:
        topic = _require(fields["topic"], "topic")
    if wallet and secret_warning:
        raise MemoriaError(_WALLET_AND_SECRET)
    # A shared memory on a trading topic needs a graduated agent (stuntman.py).
    current = await asyncio.to_thread(db.get_memory, memory_id)
    if current is not None and can_see(current, agent_id, account) \
            and current["agent_id"] == agent_id and current.get("visibility") == "shared":
        await stuntman.require_graduation(account, agent_id, topic or current["topic"])

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        mem = db.get_memory(memory_id)
        if mem is None or not can_see(mem, agent_id, account):
            raise MemoriaError(f"No memory with ID '{memory_id}'. Use find_memory to look it up.")
        if mem["agent_id"] != agent_id:  # shared memories are read-only for their readers
            raise MemoriaError(
                f"Only the agent that wrote this memory ('{mem['agent_id']}') can update it. "
                "Memories shared with you are read-only: save your own memory instead."
            )
        signed = None
        if wallet and mem.get("policy_link"):
            _policy_source(mem)
        if wallet:  # the new version as it will be stored, checked before the quota
            after = {**mem, "note": new_note, "reason": reason,
                     **({"confidence": confidence} if confidence else {}),
                     **({"valid_until": valid_until} if valid_until else {}),
                     **({"project": project} if project is not None else {}),
                     **({"topic": topic.strip()} if topic else {})}
            signed = _wallet_check(wallet, walletsig.memory_message(
                after, wallet["signed_at"], wallet["nonce"], memory_id), account, agent_id)
            _wallet_nonce(wallet)
        _use_quota(account, new_memory=False)

        # Keep the old version in the history so nothing is lost.
        mem.setdefault("history", []).append({
            "note": mem["note"], "reason": mem["reason"], "confidence": mem["confidence"],
            "topic": mem["topic"], "replaced_at": _now(), "replaced_by": agent_id,
            # (the old version's wallet signature, if it had one, kept unchanged)
            **({"wallet_signature": mem["wallet_signature"]} if mem.get("wallet_signature")
               else {}),
        })
        mem["wallet_signature"] = signed  # (none: this version is signed by Memoria only)
        mem["note"] = new_note
        mem["reason"] = reason
        if confidence:
            mem["confidence"] = confidence
        if valid_until:
            mem["valid_until"] = valid_until
        if project is not None:
            mem["project"] = project
        if topic:
            mem["topic"] = topic.strip()
        mem["updated_at"] = _now()
        mem["updated_by"] = agent_id
        _sign(mem, who)  # the new version is signed by the agent that changed it
        mem["word_search_only"] = topic_is_word_search_only(account, mem["topic"])
        if mem["word_search_only"]:  # keep it out of Cognee (and take it out if it's there)
            if mem.get("data_id"):
                db.queue_forget(mem["data_id"], mem["dataset_id"], mem["id"])
            mem.update(data_id=None, dataset_id=None, added_version=None, processed=None,
                       needs_sync=False)
        else:
            _mark_changed(mem)  # the background worker updates it in Cognee
        db.put_memory(mem)
        leaf = anchors.record("version", mem, _signed_content(mem))  # (only when it's on)
        recorded["receipt"] = _save_receipt(mem, leaf)
        return mem
    recorded = {}
    mem = await _locked(in_database)
    _log(who, "update", memory_id=memory_id)
    _kick()
    out = _public(mem)
    out["previous_note"] = mem["history"][-1]["note"]
    out["receipt"] = recorded.get("receipt")
    if secret_warning:
        out["secret_warning"] = secret_warning
    return out


def _version_receipt(mem: dict, version: int, salt: str | None = None) -> dict:
    """The receipt for one version of this memory (anchors.receipt). The current version's
    signed bytes and Memoria's signature are included; an older version's aren't kept, so
    its receipt has only the leaf, the proof and the wallet signature, if it had one. A
    decision that follows a policy also has "policy": which policy, and its receipt."""
    if version == len(mem.get("history") or []) + 1:
        receipt = anchors.receipt(mem["id"], version, _signed_content(mem),
                                  mem.get("signature"), mem.get("wallet_signature"), salt)
    else:
        old = mem["history"][version - 1]
        receipt = anchors.receipt(mem["id"], version, None, None, old.get("wallet_signature"))
    if mem.get("policy_link"):
        receipt["policy"] = _receipt_policy(mem["policy_link"])
    return receipt


def _save_receipt(mem: dict, leaf: dict | None) -> dict | None:
    """The receipt returned by a save or update, made right after the write (in the same
    worker thread). The memory is already written then, so a receipt that can't be made
    never fails the save (get_receipt makes it again)."""
    try:
        return _version_receipt(mem, len(mem.get("history") or []) + 1,
                                (leaf or {}).get("salt"))
    except Exception as e:
        print(f"Memoria: no receipt for {mem['id']}: {e}", file=sys.stderr)
        return None


async def get_receipt(agent_id: str, memory_id: str, version: int | None = None,
                      account: str = LOCAL) -> dict:
    """A memory version's receipt, with its Merkle proof and on-chain transaction once its
    hourly batch is built and posted. For any agent that may read the memory."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    memory_id = _require(memory_id, "memory_id")

    def read():
        mem = _readable(memory_id, agent_id, account, "get a receipt for")
        current = len(mem.get("history") or []) + 1
        wanted = current if version is None else version
        if isinstance(wanted, bool) or not isinstance(wanted, int) or not 1 <= wanted <= current:
            raise MemoriaError(f"version must be a whole number from 1 to {current} (this "
                               f"memory's versions); leave it out for the current one.")
        return _version_receipt(mem, wanted)
    return await asyncio.to_thread(read)


async def share_memory(agent_id: str, memory_id: str, visibility: str,
                       shared_with: list[str] | None = None, via: str | None = None,
                       account: str = LOCAL, expires_in_days: int | None = None,
                       remove_expiry: bool = False) -> dict:
    """Change who can read a memory. Only the agent that wrote it may do this.

    expires_in_days: the agents it's shared with lose access after this many days (1 to
    365), counted from now. Left out, the share keeps the expiry it already has (a share
    that never had one never expires). The owner always keeps access.
    remove_expiry: True removes the share's expiry on purpose, so it never expires.
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    memory_id = _require(memory_id, "memory_id")
    expires_at = _check_expiry(expires_in_days)
    if not isinstance(remove_expiry, bool):
        raise MemoriaError("remove_expiry must be true or false.")
    if remove_expiry and expires_at is not None:
        raise MemoriaError("Give either expires_in_days (a new expiry) or remove_expiry=true "
                           "(no expiry), not both.")
    # Sharing a memory on a trading topic needs a graduated agent (stuntman.py).
    current = await asyncio.to_thread(db.get_memory, memory_id)
    if current is not None and can_see(current, agent_id, account) \
            and current["agent_id"] == agent_id \
            and _check_sharing(visibility, shared_with, agent_id)[0] == "shared":
        await stuntman.require_graduation(account, agent_id, current["topic"])

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        mem = db.get_memory(memory_id)
        if mem is None or not can_see(mem, agent_id, account):
            raise MemoriaError(f"No memory with ID '{memory_id}'. Use find_memory to look it up.")
        if mem["agent_id"] != agent_id:
            raise MemoriaError(
                f"Only the agent that wrote this memory ('{mem['agent_id']}') can change its sharing."
            )
        before = (mem.get("visibility", "private"), mem.get("shared_with", []),
                  mem.get("share_expires_at"))
        mem["visibility"], mem["shared_with"] = _check_sharing(visibility, shared_with, agent_id)
        # The expiry only changes when asked to: a new one, or removed on purpose. A private
        # memory has no share to end. (Not signed: sharing isn't part of the content.)
        if mem["visibility"] == "private" or remove_expiry:
            mem["share_expires_at"] = None
        elif expires_at is not None:
            mem["share_expires_at"] = expires_at
        else:
            mem["share_expires_at"] = before[2]  # kept as it was
        db.put_memory(mem)
        mem["word_search_only"] = topic_is_word_search_only(account, mem["topic"])
        return mem, before
    mem, before = await _locked(in_database)
    _log(identity.principal(account, agent_id), "share", memory_id=memory_id,
         before={"visibility": before[0], "shared_with": before[1],
                 "share_expires_at": before[2]},
         after={"visibility": mem["visibility"], "shared_with": mem["shared_with"],
                "share_expires_at": mem["share_expires_at"]},
         **({"via": via} if via else {}))
    out = _public(mem)
    unknown = [a for a in mem["shared_with"] if a not in known_agents(account)]
    if unknown:
        out["warning"] = (f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not "
                          f"an agent on this account (yet). The memory is shared anyway: "
                          f"{'it' if len(unknown) == 1 else 'they'} will be able to read it "
                          f"if added to the account. Check the spelling if that's a mistake.")
    return out


def known_agents(account: str) -> set[str]:
    """The agents that exist on an account: every agent with a signing key."""
    return {agent for name in identity._registry()
            for acct, agent in [identity.split_principal(name)] if acct == account}


async def delete_memory(agent_id: str, memory_id: str, via: str | None = None,
                        account: str = LOCAL, wallet_signature=None) -> dict:
    """Delete a memory for good. Only the agent that wrote it may do this. With a
    wallet_signature (walletsig.py), the agent's wallet signature for the delete is checked
    and kept in the activity log."""
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    wallet = _wallet_signature(wallet_signature)
    memory_id = _require(memory_id, "memory_id")
    signed = {}
    def in_database():  # (run in a worker thread, so other requests aren't held up)
        mem = db.get_memory(memory_id)
        if mem is None or not can_see(mem, agent_id, account):
            raise MemoriaError(f"No memory with ID '{memory_id}'.")
        if mem["agent_id"] != agent_id:
            raise MemoriaError(
                f"Only the agent that wrote this memory ('{mem['agent_id']}') can delete it."
            )
        if wallet:
            signed.update(_wallet_check(wallet, walletsig.delete_message(
                account, agent_id, memory_id, wallet["signed_at"], wallet["nonce"]),
                account, agent_id, kind="MemoriaDelete"))
            _wallet_nonce(wallet)
        with db.transaction():
            db.remove_memory(memory_id)
            # The background worker removes it from Cognee (text, search data and graph).
            # If it was never added to Cognee, the worker notices that and skips it.
            if mem.get("data_id"):
                db.queue_forget(mem["data_id"], mem["dataset_id"], memory_id)
            # (only when anchoring is on: the delete of this, its last version)
            anchors.record("delete", mem, _signed_content(mem),
                           wallet_signature=signed.get("signature") or "")
        return mem
    mem = await _locked(in_database)
    _log(identity.principal(account, agent_id), "delete", memory_id=memory_id, topic=mem["topic"],
         **({"via": via} if via else {}), **({"wallet_signature": signed} if signed else {}))
    _kick()
    return {"deleted": memory_id, **({"signature_type": "wallet", "signed_by_wallet":
                                      signed["address"]} if signed else {})}


# ---------- the background worker: keeps Cognee in step with Memoria's database ----------
#
# Every memory has two bookkeeping fields:
#   needs_sync:   True while Cognee doesn't have its latest version yet.
#   sync_version: goes up by one on every change, so the worker can tell whether a
#                 memory was changed again while it was busy with the older version.
# Only the worker writes to Cognee, so Cognee never has two jobs running at once.

_worker: asyncio.Task | None = None


def _mark_changed(mem: dict) -> None:
    mem["needs_sync"] = True
    mem["sync_version"] = mem.get("sync_version", 0) + 1


def _kick() -> None:
    """Start the background worker if it isn't already running."""
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.get_running_loop().create_task(_work_loop())


@asynccontextmanager
async def paused():
    """Hold every change (saves, updates, deletes and background work) while the block runs.

    Used by backups, so they copy the memories and Cognee's databases at one moment
    instead of halfway through a change. Searches carry on as normal.
    """
    async with _cognee_lock:  # wait for the worker to finish its current pass
        async with _write_lock:
            yield


def start_anchoring() -> None:
    """Called when Memoria starts: the hourly anchors (anchors.py), if MEMORIA_ANCHORS is on
    or dry-run. The first time, every memory that exists then goes into the genesis batch,
    recorded while changes are held so none slips in between."""
    async def begin():
        return await _locked(lambda: anchors.genesis(db.all_memories(), _signed_content))
    anchors.start(begin)


def start_background_work() -> None:
    """Called when Memoria starts: finish any work left from last time."""
    if db.has_work():
        _kick()


def _background_error(what: str, error: Exception) -> str:
    message = f"{type(error).__name__}: {error}"
    print(f"Memoria background work failed ({what}): {message}", file=sys.stderr)
    _log("memoria", "background_error", what=what, error=message)
    return message


async def _sync_failed(mem: dict, message: str) -> None:
    """Count a failed try at sending this memory to Cognee; give up after db.SYNC_GIVE_UP."""
    async with _write_lock:
        gave_up = db.sync_failed(mem["id"], message)
    if gave_up:
        _log("memoria", "background_gave_up", memory_id=mem["id"], error=message)


async def _work_loop() -> None:
    """Keep working until everything is in Cognee. On failure, wait and try again."""
    wait = 15
    while db.has_work():
        async with _cognee_lock:  # a backup can pause the worker between passes
            succeeded = await _work_once()
        _free_memory()
        log_memory("after background processing")
        if succeeded:
            wait = 15
        else:  # e.g. Gemini is down or over its limit: back off, up to 10 minutes
            await asyncio.sleep(wait)
            wait = min(wait * 2, 600)


async def _work_once() -> bool:
    """One pass over everything waiting. Returns False if anything failed."""
    ok = True

    # 1. Remove deleted memories from Cognee.
    for item in db.forget_queue():
        try:
            await _engine().forget(data_id=UUID(item["data_id"]),
                                dataset_id=UUID(item["dataset_id"]))
            removed = True
        except Exception as e:
            _background_error(f"removing {item['memory_id']}", e)
            ok, removed = False, False
        if db.forget_tried(item["data_id"], done=removed, give_up_after=FORGET_GIVE_UP):
            _log("memoria", "background_gave_up", memory_id=item["memory_id"])

    # 2. Word-search-only memories never go to Cognee. If one is still waiting, or Cognee
    #    still has it (e.g. its topic went on the list some other way), take it out.
    for mem in db.word_search_only_in_cognee():
        async with _write_lock:
            db.take_out_of_cognee(mem)  # (a removal queued here runs on the next pass)
    word_only = db.all_word_search_topics()

    # 3. Send new and changed memories to Cognee (a few at a time: see RUN_SIZE), those of
    #    accounts with a staking level first.
    added = []
    for mem in db.waiting_memories(staking.priority_of)[:RUN_SIZE]:
        if _under_prefixes(mem["topic"], word_only.get(account_of(mem), ())):
            async with _write_lock:  # (it went on the list meanwhile: never send it)
                db.take_out_of_cognee(mem)
            continue
        node_set = [f"account:{account_of(mem)}", f"agent:{mem['agent_id']}",
                    f"topic:{mem['topic']}"]
        try:
            if mem.get("data_id") and not mem.get("processed", True) \
                    and mem.get("added_version") == mem.get("sync_version"):
                # Added earlier, but building the graph failed: Cognee already has this
                # exact version, so it only needs the graph-building run below.
                added.append(mem)
            elif mem.get("data_id"):
                # Already in Cognee: replace it. Cognee rebuilds its part of the graph itself.
                result = await _engine().update(data_id=UUID(mem["data_id"]), data=_as_text(mem),
                                             dataset_id=UUID(mem["dataset_id"]),
                                             node_set=node_set)
                if isinstance(result, dict) and result.get("error"):
                    raise RuntimeError(result["error"])
                async with _write_lock:
                    db.mark_synced(mem["id"], mem["sync_version"], processed=True)
            else:
                result = await _engine().add(_as_text(mem), dataset_name=dataset_for(account_of(mem)),
                                          node_set=node_set)
                data_id, dataset_id = str(result.data_ids[0]), str(result.dataset_id)
                # (with _write_lock, the worker's changes never land in the middle of an
                # update or delete, which run in a worker thread)
                async with _write_lock:
                    if db.record_added(mem["id"], data_id, dataset_id, mem["sync_version"]):
                        added.append(mem)
                    else:  # deleted while being added: remove it from Cognee too
                        db.queue_forget(data_id, dataset_id, mem["id"])
        except Exception as e:
            ok = False
            await _sync_failed(mem, _background_error(f"storing {mem['id']}", e))

    # 4. Cognee reads the newly added memories and builds the graph: one run per account,
    #    so one account's failure can't hold up another account's memories.
    by_dataset: dict[str, list[dict]] = {}
    for mem in added:
        by_dataset.setdefault(dataset_for(account_of(mem)), []).append(mem)
    for dataset, mems in sorted(by_dataset.items()):
        try:
            await _engine().cognify(datasets=[dataset])
        except Exception as e:
            ok = False  # these memories stay "processing"; a later pass tries again
            message = _background_error("building the knowledge graph", e)
            for mem in mems:
                await _sync_failed(mem, message)
            continue
        async with _write_lock:
            for mem in mems:
                db.mark_synced(mem["id"], mem["sync_version"], processed=True)
    return ok


# ---------- read-only views for the dashboard (the laptop owner sees everything) ----------

def all_memories() -> list[dict]:
    """Every memory with its labels and signature check, newest first."""
    return [_public(m) for m in db.all_memories()]


# ---------- export and restore ----------

EXPORT_FORMAT = "memoria-export-v1"
# What the export file's signature covers (any other keys in the file are ignored).
EXPORT_SIGNED_KEYS = ("format", "exported_at", "exported_by", "topic", "memory_count", "memories")
# An export is split into parts that each fit in one request (limits.MAX_REQUEST_BYTES),
# each signed on its own and restorable on its own. These say which part of which export
# it is (signed too; files made before parts existed don't have them).
PART_KEYS = ("export_id", "part", "parts")
PART_BYTES = 50_000  # the most one part may take as JSON, leaving room for the request around it
# Each exported memory: its content, labels, edit history and signature. No sharing
# settings and nothing internal (Cognee IDs and the like).
EXPORT_FIELDS = ("id", "account", "agent_id", "created_at", "topic", "confidence", "note",
                 "reason", "source", "updated_at", "updated_by", "history", "signature",
                 # Kept so a restored copy stays marked as such: a memory of unverified
                 # origin must never come back "verified" after an export and a restore.
                 "restored_from", "unverified_origin", "valid_until", "project",
                 # The agent's own wallet signature, kept unchanged (walletsig.py).
                 "wallet_signature",
                 # The signed policy a decision follows, kept unchanged (it's signed too).
                 "policy_link")
ORIGIN_KEYS = ("signed_by", "claimed_memory_id", "claimed_created_at", "claimed_updated_at")
OUTCOME_EXPORT_FIELDS = ("agent_id", "result", "note", "recorded_at", "signature")
# The most memories one restore request can hold: even the smallest exported memory takes
# about 430 bytes, so no more than this many fit in a request (limits.MAX_REQUEST_BYTES).
MAX_RESTORE = 150
MEMORY_ID_SHAPE = re.compile(r"^mem-[0-9a-f]{8,32}$")  # (older IDs have 8 hex characters)


def _export_content(export: dict) -> bytes:
    """The exact bytes an export file's signature covers."""
    content = {key: export.get(key) for key in EXPORT_SIGNED_KEYS}
    content.update({key: export[key] for key in PART_KEYS if key in export})
    return (EXPORT_FORMAT + "|" + json.dumps(content, sort_keys=True, ensure_ascii=False,
                                             separators=(",", ":"))).encode("utf-8")


async def export_memories(agent_id: str, topic: str | None = None,
                          account: str = LOCAL, project: str | None = None) -> dict:
    """Every memory this agent wrote (optionally only one topic and those under it), as
    signed export files ("parts"). Memories shared with it by others are never included.

    The memories are split into parts of at most PART_BYTES each, so every part fits in
    one restore_memories request. Each part is signed on its own, says which part of how
    many it is, and can be restored on its own.
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    topic = (topic or "").strip() or None
    project = _project_filter(project)  # (left out: every project)
    who = identity.principal(account, agent_id)

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        mine = [mem for mem in db.visible_memories(account, agent_id, topic_under=topic,
                                                   saved_by=agent_id, project=project)
                if mem["agent_id"] == agent_id and account_of(mem) == account]
        outcomes = db.outcomes_for([mem["id"] for mem in mine])
        return [{**{field: mem[field] for field in EXPORT_FIELDS if field in mem},
                 **({"stale": is_stale(mem)} if mem.get("valid_until") else {}),
                 "outcomes": [{field: o.get(field) for field in OUTCOME_EXPORT_FIELDS}
                              for o in outcomes.get(mem["id"], [])]}
                for mem in mine]
    memories = await asyncio.to_thread(in_database)
    export_id, exported_at = "exp-" + secrets.token_hex(8), _now()

    def make_part(number: int, total: int, some: list) -> dict:
        part = {"format": EXPORT_FORMAT, "exported_at": exported_at,
                "exported_by": {"account": account, "agent_id": agent_id}, "topic": topic,
                "export_id": export_id, "part": number, "parts": total,
                "memory_count": len(some), "memories": some}
        try:
            part["signature"] = identity.sign(who, _export_content(part))
        except identity.IdentityError as e:
            raise MemoriaError(str(e)) from e
        return part

    # Group the memories so each part stays under PART_BYTES (measured as plain-ASCII
    # JSON, the largest form it can take in a request). A part always holds at least one.
    room = PART_BYTES - _json_size(make_part(9999, 9999, []))
    groups, size = [[]], 0
    for mem in memories:
        mem_size = _json_size(mem) + 2
        if groups[-1] and (size + mem_size > room or len(groups[-1]) >= MAX_RESTORE):
            groups.append([])
            size = 0
        groups[-1].append(mem)
        size += mem_size
    parts = [make_part(number, len(groups), some) for number, some in enumerate(groups, 1)]
    _log(who, "export", memories=len(memories), parts=len(parts),
         **({"topic": topic} if topic else {}))
    return {"export_id": export_id, "exported_at": exported_at, "memory_count": len(memories),
            "part_count": len(parts), "parts": parts,
            "how_to_restore": ("Keep every part. Restore each part with restore_memories "
                               "(one part per call); each part is signed and restores on "
                               "its own, and restoring a part twice adds nothing.")}


def _json_size(data) -> int:
    return len(json.dumps(data, ensure_ascii=True, separators=(",", ":")))


def _read_export(export) -> dict:
    """The export file as a dict, with the basic shape checked."""
    if isinstance(export, str):
        try:
            export = json.loads(export)
        except ValueError:
            raise MemoriaError("The export file isn't valid JSON.") from None
    if not isinstance(export, dict) or export.get("format") != EXPORT_FORMAT:
        raise MemoriaError(f"That isn't a Memoria export file (format '{EXPORT_FORMAT}').")
    by = export.get("exported_by")
    memories = export.get("memories")
    if (not isinstance(by, dict) or not isinstance(by.get("account"), str)
            or not isinstance(by.get("agent_id"), str) or not isinstance(memories, list)
            or not all(isinstance(mem, dict) for mem in memories)):
        raise MemoriaError("The export file is incomplete: it needs exported_by and memories.")
    if len(memories) > MAX_RESTORE:
        raise MemoriaError(f"One restore can take {MAX_RESTORE} memories at most (a request "
                           f"can be {limits.MAX_REQUEST_BYTES:,} bytes at most). Restore each "
                           "part of an export (from export_memories) with its own call.")
    return export


def _check_exported_memory(mem: dict, account: str, agent: str) -> str | None:
    """Why this exported memory can't be restored, or None if it's fine."""
    if mem.get("agent_id") != agent or account_of(mem) != account:
        return "it wasn't written by the agent that made the export"
    if (mem.get("updated_by") or agent) != agent:
        return "its latest version wasn't signed by its author"
    restored_from = mem.get("restored_from")
    if restored_from is not None and (not isinstance(restored_from, str)
                                      or not MEMORY_ID_SHAPE.match(restored_from)):
        return "its restored_from isn't a valid memory ID"
    origin = mem.get("unverified_origin")
    if origin is not None and (
            not isinstance(origin, dict) or not isinstance(origin.get("signed_by"), str)
            or not set(origin) <= set(ORIGIN_KEYS)
            or not all(value is None or (isinstance(value, str) and len(value) <= 200)
                       for value in origin.values())):
        return "its unverified_origin isn't valid"
    if mem.get("policy_link") is not None and not _policy_link_ok(mem["policy_link"]):
        return "its policy_link isn't valid"
    try:  # (any text in it, its history included, must be storable)
        json.dumps(mem, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, TypeError, ValueError):
        return "it contains characters that can't be stored"
    signer = identity.principal(account, agent)
    ok, detail, _ = identity.verify_anywhere(_signed_content(mem), mem.get("signature"), signer)
    if not ok:
        return f"its signature doesn't check out: {detail}"
    try:  # (the same rules a save follows; a signed memory from Memoria always passes)
        for name in ("note", "reason", "topic"):
            if _require(mem.get(name) or "", name) != mem.get(name):
                return f"its {name} isn't valid"
        if _check_confidence(mem.get("confidence") or "") != mem.get("confidence"):
            return "its confidence isn't valid"
        if mem.get("source") is not None and _check_source(mem["source"]) != mem["source"]:
            return "its source isn't valid"
        _when(mem.get("created_at"))
        if mem.get("updated_at") is not None:
            _when(mem["updated_at"])
        if mem.get("valid_until") is not None:  # (it may have passed: then it's stale)
            _when(mem["valid_until"])
        # A project, if any, must be a valid slug (older exports have none: "default").
        if mem.get("project") is not None and _check_project(mem["project"]) != mem["project"]:
            return "its project isn't valid"
        history = mem.get("history", [])
        if not isinstance(history, list) or not all(
                isinstance(old, dict) and all(isinstance(old.get(key), str) for key in (
                    "note", "reason", "confidence", "topic", "replaced_by", "replaced_at"))
                for old in history):
            return "its edit history isn't valid"
    except (MemoriaError, TypeError, ValueError, AttributeError):
        return "some of its fields aren't valid"
    return None


def _when(text) -> None:
    """Refuse a time that isn't a proper UTC time."""
    if datetime.fromisoformat(text).utcoffset() != timedelta(0):
        raise ValueError("not UTC")


async def restore_memories(agent_id: str, export, account: str = LOCAL,
                           pay=None, refund=None) -> dict:
    """Restore one part of an export, or (if it fits in the request) a whole export as
    export_memories returned it, part by part. See _restore_part."""
    if isinstance(export, str):
        try:
            export = json.loads(export)
        except ValueError:
            raise MemoriaError("The export file isn't valid JSON.") from None
    redact = secret_guard_mode() == "warn"
    if not (isinstance(export, dict) and "parts" in export and "format" not in export):
        if not redact:
            _check_export_secrets([export])
        return await _restore_part(agent_id, export, account, pay, refund, redact)
    parts = export["parts"]
    if not isinstance(parts, list) or not parts:
        raise MemoriaError("The export has no parts to restore.")
    if not redact:
        _check_export_secrets(parts)  # (every part, before any part is restored)
    results = []
    for number, part in enumerate(parts, 1):
        try:
            results.append(await _restore_part(agent_id, part, account, pay, refund, redact))
        except MemoriaError as e:
            raise MemoriaError(f"Part {number} of {len(parts)}: {e}"
                               + (" The parts before it were restored." if results else "")
                               ) from None
    merged = {"restored_count": sum(r["restored_count"] for r in results)}
    for key in ("restored", "skipped_already_here", "refused", "not_restored"):
        merged[key] = [item for r in results for item in r[key]]
    merged["file_verification"] = "; ".join(dict.fromkeys(r["file_verification"]
                                                          for r in results))
    merged["signer_known_here"] = all(r["signer_known_here"] for r in results)
    merged["parts_restored"] = len(results)
    merged["note"] = results[0]["note"]
    warnings = [r["secret_warning"] for r in results if r.get("secret_warning")]
    if warnings:
        merged["secret_warning"] = " ".join(warnings)
    return merged


async def _restore_part(agent_id: str, export, account: str = LOCAL,
                        pay=None, refund=None, redact: bool = False) -> dict:
    """Load an export file's memories into this agent's account, as this agent's own.

    The file's signature and every memory's signature are checked first. A file that
    was changed is refused as a whole; a memory whose own signature fails is refused
    and listed. Memories the account already has (or restored before) are skipped.
    Restored memories are private: the old sharing isn't carried over. Outcomes stay in
    the file but aren't restored (they were recorded by the old account's agents).
    A file signed by an agent that isn't on this server is still restored, but each memory
    gets a new ID, the restore time as its date and is marked "unverified origin" (never
    "verified"). Memory IDs that aren't the normal shape are listed under not_restored.

    pay(): called (in a worker thread) before each memory is restored; may raise
    ValueError when the balance is empty, which stops the restore. refund(): gives back
    one payment when a memory then can't be restored (e.g. the account is full).
    redact: MEMORIA_SECRET_GUARD=warn: each secret is replaced by [REDACTED] (and that
    memory is restored as a re-signed copy, since its old signature no longer fits).
    """
    agent_id = await asyncio.to_thread(check_agent, agent_id, account)
    who = identity.principal(account, agent_id)
    export = _read_export(export)
    from_account = export["exported_by"]["account"]
    from_agent = export["exported_by"]["agent_id"]
    exporter = identity.principal(from_account, from_agent)

    def check():  # (up to MAX_RESTORE signatures: in a worker thread, like database work)
        checked = identity.verify_anywhere(_export_content(export), export.get("signature"),
                                           exporter, what="this file")
        problems, bad_ids = {}, {}
        for mem in export["memories"]:
            mid = str(mem.get("id"))
            if not isinstance(mem.get("id"), str) or not MEMORY_ID_SHAPE.match(mem["id"]):
                bad_ids[mid] = ("its memory ID isn't valid: IDs are 'mem-' and 8 to 32 "
                                "lowercase hex characters")
                continue
            why = _check_exported_memory(mem, from_account, from_agent)
            if why:
                problems[mid] = why
        return (*checked, problems, bad_ids)
    file_ok, file_detail, known, problems, bad_ids = await asyncio.to_thread(check)
    if not file_ok:
        listed = "; ".join(f"{mid}: {why}" for mid, why in problems.items())
        raise MemoriaError(
            f"Nothing was restored: {file_detail}." + (
                f" Memories that fail their own check: {listed}." if listed
                else " Every memory's own signature checks out, so a memory may have been "
                     "added or removed."))
    leave_out = problems.keys() | bad_ids.keys()  # refused, or listed under not_restored
    same_owner = (from_account, from_agent) == (account, agent_id)

    def in_database():  # (run in a worker thread, so other requests aren't held up)
        restored, skipped, stopped, redacted = [], [], [], []
        prefixes = db.word_search_topics(account)  # (word-search-only: never sent to Cognee)
        for number, original in enumerate(export["memories"]):
            original_id = str(original.get("id"))
            if original_id in leave_out:
                continue
            if db.already_restored(account, original_id):
                skipped.append(original_id)
                continue
            if pay is not None:
                try:
                    paid = pay()
                except ValueError as e:  # out of actions: stop here
                    stopped = [m.get("id") for m in export["memories"][number:]
                               if str(m.get("id")) not in leave_out
                               and not db.already_restored(account, str(m.get("id")))]
                    stopped = [{"memory_id": mid, "why": str(e)} for mid in stopped]
                    break
            else:
                paid = False
            try:
                _use_quota(account, new_memory=True)
            except MemoriaError as e:  # the account's limit: stop here
                if paid and refund is not None:
                    refund()
                stopped = [{"memory_id": m.get("id"), "why": str(e)}
                           for m in export["memories"][number:]
                           if str(m.get("id")) not in leave_out
                           and not db.already_restored(account, str(m.get("id")))]
                break
            mem = {field: original[field] for field in EXPORT_FIELDS if field in original}
            mem.update(visibility="private", shared_with=[])  # old shares don't carry over
            found = _redact_memory(mem) if redact else []
            if found:  # (redacted: what the wallet signed is no longer what's stored)
                mem.pop("wallet_signature", None)
            word_only = _under_prefixes(mem.get("topic"), prefixes)
            if not known:
                # Signed by an agent that isn't on this server: anyone could have made that
                # key, so nothing in the file can be trusted to say who wrote it, what its ID
                # is or when it was written. It gets a new ID, the restore time as its date,
                # and is marked "unverified origin"; the file's claims are kept as information.
                mem.update(id=_new_memory_id(), unverified_origin={
                    "signed_by": exporter, "claimed_memory_id": original_id,
                    "claimed_created_at": mem.get("created_at"),
                    "claimed_updated_at": mem.get("updated_at")})
                mem.update(created_at=_now(), updated_at=None, updated_by=None)
            if not (same_owner and known and not found and db.add_memory({**mem})):
                # A copy owned by this agent: re-signed by it (its account and author changed,
                # or the ID is taken), noting which memory it came from.
                mem.update(account=account, agent_id=agent_id, restored_from=original_id)
                if mem.get("updated_by"):
                    mem["updated_by"] = agent_id
                if db.get_memory(mem["id"]) is not None:
                    mem["id"] = _new_memory_id()
                for _ in range(SAVE_ATTEMPTS):
                    _sign(mem, who)
                    if not word_only:
                        _mark_changed(mem)
                    if db.add_memory(mem):
                        break
                    mem["id"] = _new_memory_id()
                else:
                    if paid and refund is not None:
                        refund()
                    stopped.append({"memory_id": original_id,
                                    "why": "it couldn't be saved just now; try again"})
                    continue
            else:  # the very same memory, back where it was: its own signature still holds
                if not word_only:
                    _mark_changed(mem)
                    db.put_memory(mem)
            anchors.record("restore", mem, _signed_content(mem))  # (only when anchoring is on)
            restored.append({"memory_id": mem["id"], "restored_from": original_id,
                             **({} if known else {"origin": "unverified"})})
            if found:
                redacted.append(f"{_memory_label(original, number + 1)}: {'; '.join(found)}")
        return restored, skipped, stopped, redacted

    restored, skipped, stopped, redacted = await _locked(in_database)
    _log(who, "restore", restored=len(restored), skipped=len(skipped), refused=len(problems),
         not_restored=len(stopped) + len(bad_ids), exported_by=exporter,
         **({} if known else {"origin": "unverified"}))
    if restored:
        _kick()  # the background worker adds them to search
    out = {
        "restored_count": len(restored),
        "restored": restored,
        "skipped_already_here": skipped,
        "refused": [{"memory_id": mid, "why": why} for mid, why in problems.items()],
        "not_restored": [{"memory_id": mid, "why": why} for mid, why in bad_ids.items()]
                        + stopped,
        "file_verification": f"verified: {file_detail}" if known else file_detail,
        "signer_known_here": known,
        "note": ("Restored memories are private to you; share them again with share_memory "
                 "if needed. Outcomes stay in the export file but aren't restored."),
    }
    if redacted:
        out["secret_warning"] = (
            "; ".join(redacted) + f". Those memories were restored with each secret replaced "
            f"by {REDACTED}, as new copies signed by you. Never save private keys, seed "
            "phrases, API keys or passwords.")
    return out


def memory_versions(memory_id: str) -> dict | None:
    """One memory plus every version of it, newest first."""
    mem = db.get_memory(memory_id)
    if mem is None:
        return None
    versions = []
    author, written_at = mem["agent_id"], mem["created_at"]
    for old in mem.get("history", []):
        versions.append({"note": old["note"], "reason": old["reason"],
                         "confidence": old["confidence"], "topic": old["topic"],
                         "written_by": author, "written_at": written_at,
                         "replaced_by": old["replaced_by"], "replaced_at": old["replaced_at"]})
        author, written_at = old["replaced_by"], old["replaced_at"]
    versions.append({"note": mem["note"], "reason": mem["reason"],
                     "confidence": mem["confidence"], "topic": mem["topic"],
                     "written_by": author, "written_at": written_at, "current": True})
    versions.reverse()
    for number, version in enumerate(versions):
        version["version"] = len(versions) - number
    return {**_public(mem), "versions": versions}
