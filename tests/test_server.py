"""The login check in front of the agents' server (server.py)."""
import asyncio
import json

import identity
import server


def call(headers):
    """Send one request through LoginCheck. Returns (what the inner app saw, responses sent)."""
    seen, sent = {}, []

    async def inner_app(scope, receive, send):
        seen["headers"] = dict(scope["headers"])

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": headers}
    asyncio.run(server.LoginCheck(inner_app)(scope, receive, send))
    return seen.get("headers"), sent


def status(sent):
    return sent[0]["status"] if sent else None


def test_request_without_pass_is_refused(keys):
    seen, sent = call([])
    assert seen is None and status(sent) == 401
    assert json.loads(sent[1]["body"])["error"] == "unauthorized"


def test_request_with_bad_pass_is_refused(keys):
    seen, sent = call([(b"authorization", b"Bearer v1.alice.123.nonsense")])
    assert seen is None and status(sent) == 401


def test_valid_pass_lets_the_proven_agent_through(keys):
    token = identity.make_token("alice")
    seen, sent = call([(b"authorization", f"Bearer {token}".encode())])
    assert sent == [] and seen[b"x-memoria-agent"] == b"alice"


def test_agent_cant_claim_another_identity_with_a_header(keys):
    token = identity.make_token("alice")
    seen, _ = call([(b"authorization", f"Bearer {token}".encode()),
                    (b"x-memoria-agent", b"bob"), (b"X-Memoria-Agent", b"carol")])
    claimed = [v for k, v in seen.items() if k.lower() == b"x-memoria-agent"]
    assert claimed == [b"alice"]


def test_claimed_identity_without_pass_is_still_refused(keys):
    seen, sent = call([(b"x-memoria-agent", b"alice")])
    assert seen is None and status(sent) == 401


def test_all_memory_tools_are_offered():
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert names == {"save_memory", "find_memory", "list_memories", "update_memory",
                     "share_memory", "delete_memory", "record_outcome", "get_outcomes",
                     "export_memories", "restore_memories", "list_projects",
                     "list_word_search_topics", "set_word_search_topics", "get_receipt",
                     "start_context"}


EXPECTED_AUTO_USE = (
    "Memoria is this agent's long-term, signed memory. Use it automatically, without being "
    "asked:\n"
    "- At the start of a session, call start_context once and use what it returns. Don't "
    "call find_memory at the start too: call it later, only when you need something "
    "specific that start_context didn't include.\n"
    "- When you finish a task or learn something worth keeping (a decision, a fact, an "
    "outcome, a mistake to avoid), call save_memory once with a short standalone note, a "
    "clear topic like project/name, and the reason.\n"
    "- When working in a named project, pass project (e.g. the folder or git repo name) on "
    "start_context, find_memory and save_memory. If you leave project out, start_context "
    "includes every project, but save_memory saves to default.\n"
    "- Never save passwords, API keys, tokens, seed phrases or other secrets.\n"
    "- Save at most once per task, and don't save small talk."
)


def test_initialize_tells_every_agent_to_use_memoria_automatically(memoria_url, devs):
    """A real client connecting over MCP gets the auto-use instructions at initialize,
    after the instructions that were there before."""
    import memoria_client

    async def scenario():
        async with memoria_client.session(
                url=memoria_url, auth=memoria_client.ApiKey(devs["acme/trader"])) as s:
            return s.initialize_result.instructions
    instructions = asyncio.run(scenario())
    assert instructions.endswith(EXPECTED_AUTO_USE)
    assert instructions.startswith("Memoria is your long-term memory.")  # kept as it was
    assert server.AUTO_USE_INSTRUCTIONS == EXPECTED_AUTO_USE
    # Only start_context is for the start: agents told to search then too would pay twice.
    assert "Before starting work" not in instructions
    assert instructions.index("start_context") < instructions.index("find_memory")
