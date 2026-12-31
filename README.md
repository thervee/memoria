# Memoria

A memory system for AI agents. Agents save what they learn, find it again later, and update it.
It's built on [Cognee](https://github.com/topoteretes/cognee) and runs on this laptop.

## How to use it
1. **Memoria starts by itself** when you log in to Windows, hidden in the background.
   A watchdog keeps it running: if Memoria crashes, it is restarted within seconds
   (waiting longer, up to 1 minute, if it keeps crashing).
   One Memoria runs on this laptop and every agent connects to it at `http://127.0.0.1:8765/mcp`
   (only this computer can reach that address).
   - To stop it: double-click `stop_memoria.bat`.
   - To start it again by hand: double-click `start_memoria.bat` (it tells you when Memoria is ready).
   - If something seems wrong, look in `memory_store\server.log`.
   - To turn off automatic start: press Windows key + R, type `shell:startup`, press Enter, and delete `Memoria`.
2. In any Claude Code session, just ask, e.g. "Check Memoria for what we know about Chainlink"
   or "Save this decision to Memoria".
3. **Manage memories in your browser** at **http://127.0.0.1:8765/dashboard**. See below.

## Dashboard
Open **http://127.0.0.1:8765/dashboard** in your browser (type `http://`, not `https://`).
It opens straight away, with no password, and runs whenever Memoria runs.
- **Only this laptop can open it**, and other websites can't make changes behind your back:
  changes are only accepted from the dashboard page itself.
- **No password means** anyone using this laptop (and any program running on it) can open the
  dashboard and see every memory, including agents' private ones.
- **See everything:** every memory with its topic, note, writer, date, confidence, verified status and sharing.
- **Search and filter** by any words, agent, topic or verified status.
- **Click a memory** to see its details, signature and every version in its history.
- **Change sharing** (private, or shared with chosen agents) and **delete** memories (after an
  "are you sure?" step). Both are done *as the agent that wrote the memory*, using its own key, the
  same rule agents follow, and the activity log marks them `"via": "dashboard"`.

## Memory viewer
A private, read-only page for browsing what **one** agent API key may read, online as well as on
this laptop (unlike the dashboard, which is laptop-only and shows everyone's memories).
- **Open** `/viewer` on the server (e.g. `http://127.0.0.1:8765/viewer` here) and paste your
  agent API key (`mem_...`). To try it, paste the public demo key from the Docs page.
- **What you see:** that agent's own memories, plus ones shared with it in the same account,
  newest first. Never another account's, and never another agent's private ones. Each shows its
  note, reason, topic, project, confidence, source (a link when it's a web address), a "Proof"
  link for a Stuntman practice trade (see Proof sources), when it was
  saved or updated, its end date (and "stale" once passed), its signature check, a "Private
  topic" mark for word-search-only topics, and its outcomes summary.
- **Search and filter** by words in the note, reason or topic (plain word search, so nothing is
  sent to Gemini), by project, by topic (that topic and everything under it) and by latest
  outcome. 20 memories a page, with "Newer" and "Older" to move between pages.
- **Read-only:** nothing on the page can save, change, share or delete a memory.
- **Free:** browsing here uses no actions. (Listing or searching through MCP, `list_memories` and
  `find_memory`, still costs 1 action each.) To stop flooding, each address can make 30 viewer
  requests a minute (`MEMORIA_VIEWER_PER_IP`), wrong keys count toward the usual lockout, and the
  account's own request limits apply.
- **Your key stays in your browser:** it's sent only in the `Authorization` header of each
  request, kept for the tab only if you tick the box (sessionStorage, never a cookie or the
  address), and **Clear key** forgets it. It's never logged.
- **On the website:** the public site (www.memoriaagent.site) is a separate project.
  `https://www.memoriaagent.site/viewer` will work once that site forwards `/viewer` and
  `/api/viewer` to this server, the same way it already forwards `/mcp`. Until then, open
  `/viewer` on the server's own address.

## The tools
| Tool | What it does |
|---|---|
| `save_memory` | Saves a note or decision, with its reason, topic and confidence (low/medium/high) |
| `start_context` | A small pack of your most important memories, for the start of a session (see below); optional `project` |
| `find_memory` | Searches memories by question or topic (can also filter by which agent saved them) |
| `list_memories` | Lists the memories you can read (your own and ones shared with you), newest first; can filter by topic (including everything under it), who saved it and how many (default 20, max 100) |
| `update_memory` | Replaces a memory's note with new information; the old version is kept in history |
| `share_memory` | Changes who can read a memory (only the agent that wrote it can do this) |
| `delete_memory` | Deletes a memory for good, with its history (only the agent that wrote it can do this; agents it's shared with can't) |
| `record_outcome` | Records whether a memory helped: `success`, `failure` or `mixed`, with an optional note (up to 500 characters). Any agent that can read the memory can record one; recording again replaces your earlier one. Signed, and free |
| `get_outcomes` | Every outcome recorded for a memory, newest first, each with its signature check |
| `get_receipt` | A memory version's receipt, to keep and check later without Memoria (`python receipts.py verify <file>`): its signed content and hash, the signatures and, once its hourly batch is built and posted, the Merkle proof, batch, root, anchor contract and transaction. `save_memory` and `update_memory` return the same receipt. Free |
| `export_memories` | Downloads every memory you wrote (optionally one topic) as signed JSON parts |
| `restore_memories` | Loads an export file back into your account, after checking every signature |
| `list_projects` | Lists the projects you have memories in (`default` first, then the rest alphabetically). Free |
| `list_word_search_topics` | Lists your account's word-search-only topic prefixes. Free |
| `set_word_search_topics` | Adds, removes or replaces your account's word-search-only topic prefixes (up to 50). Free |

Every memory is labelled with: the agent ID that wrote it, when it was saved or updated, its topic and its confidence.

**Starting a session.** Memoria tells every connected agent to call `start_context` once when a
session starts, so it begins with what it already knows without having to think of a question.
- Active policies always come first: memories signed by a wallet, with an end date still ahead, that
  pass the same checks as `save_memory`'s `policy_id`. When a `project` is given, active policies in
  the `default` project are included too, as that's where the Sign a Policy page saves them.
- Then it picks from the memories the agent may read: ones that helped before (more signed `success` than
  `failure` outcomes, and the latest one a `success`), high-confidence facts, recent decisions and
  memories shared with it. Places left over are filled with its most recent memories.
- A memory counts as a decision when it follows a signed policy, or when its topic or note says so
  (words like "decision", "decided", "chose" or "agreed").
- Memories past their `valid_until` (UTC) and expired shares are left out.
- At most 15 memories and 24,000 characters in all. A memory that doesn't fit is left out, never cut
  short, and `more_available` says there is more to find with `find_memory`.
- Each memory has the same fields as in `find_memory`, plus `included_because` (`active_policy`, `helped_before`,
  `high_confidence`, `recent_decision`, `shared_with_you` or `recent`).

**Outcomes** show whether a memory actually helped. `find_memory` and `list_memories` show an outcome
summary for every memory (how many successes, failures and mixed results, the latest one, and
whether their signatures checked out), rank memories that helped a little higher (at most 2 places),
and take an `outcome` filter (`success`, `failure`, `mixed` or `none`) for the latest outcome.
For example, an agent saves "Token X looked safe"; later another agent it's shared with calls
`record_outcome(memory_id, "failure", note="rugged")`, so everyone who finds that memory sees it failed.
Deleting a memory deletes its outcomes. The demo keys can't use these tools.

**Proof sources.** When a memory's source is exactly a Stuntman record link,
`https://stuntmanhq.xyz/a/<0x address>/t/<number>` (https, a 0x address of 40 hex characters and
a whole number, nothing before or after), the memory is marked as checkable proof of a signed
practice trade. The mark is stored with the memory, and `find_memory`, `list_memories` and the
memory viewer show it as `"proof": {"kind": "stuntman_practice_trade", "label": "proof: Stuntman
practice trade", "url": <the link>}`. Memoria only checks the link's shape and never contacts
Stuntman when saving: open the link to check the trade. A link that doesn't match exactly (http,
another host, a trailing slash, a query, a short address) is saved as a normal source, with no
mark. The mark comes from the signed source, so it isn't signed separately.

**Stuntman trust.** Memoria can ask Stuntman's witness about the agent behind a memory: is it
*ready* (`GET https://stuntmanhq.xyz/api/witness/ready?address=0x...`: its witnessed practice
trades pass Stuntman's checks) and has it *graduated* (`GET .../api/witness/graduation?address=0x...`:
a current 30-day graduation, voided by any bad trade since)? It asks about the wallets the agent
linked itself with `link_wallet` (wallets the host linked by hand don't count), and checks each
answer's signature against the witness address `0x1Bf66088421E5F50A7A99212C246CBc85192DaD4`, the
same way the stuntman npm package's `isStuntmanReady` does (code in `stuntman.py`). Answers are kept
for 5 minutes.
- `find_memory` puts memories from graduated agents first, then from ready agents, then the rest
  (each group keeps its usual order) and marks them `"agent_trust": {"stuntman": "graduated" or
  "ready", "wallet", "record", "graduated_until"}`. If Stuntman doesn't answer within 3 seconds,
  the order stays as it is.
- A **shared** memory on a trading topic (`trading` or `trading/...`) is only accepted from an agent
  with a current graduation: `save_memory`, `share_memory` and `update_memory` refuse it otherwise,
  with what to do, and use no credit. Private memories and other topics need nothing. On by default
  online; `MEMORIA_STUNTMAN_REQUIRE_GRADUATION=off` turns it off (`on` turns it on on this laptop).
- `MEMORIA_STUNTMAN=off` turns all of it off. `MEMORIA_STUNTMAN_URL` and `MEMORIA_STUNTMAN_SIGNER`
  point it at another witness.

## Paying with $MEMORIA
Memoria can be paid for with the $MEMORIA token on Robinhood Chain (see `billing.py`). It is **off**
until `MEMORIA_BILLING=on`; with it off, nothing changes and the payment tools aren't offered.

- **Price:** 1 credit = 2 actions. Balances are kept in actions. In $MEMORIA, 1 credit is worth
  $0.09375 (the $0.15 stablecoin price with 25% off plus 20% extra credits). The number of $MEMORIA
  for 1 credit is worked out from the live token price (`tokenprice.py`), so the dollar price stays the
  same whatever the token does; a payment is credited at the price when it was made.
- **What it costs:** `save_memory` and `update_memory` cost 1 action for a note of up to 1,000
  characters and 2 actions for a longer one (up to 4,000); `find_memory`, `list_memories`,
  `start_context`, `get_outcomes` and `export_memories` cost 1 action; `restore_memories` costs 1 action per memory
  restored.
  **Free:** `record_outcome`, `share_memory`, `delete_memory`, `get_receipt`, `list_projects`,
  `list_word_search_topics`, `set_word_search_topics`, `get_balance`, `wallet_challenge`,
  `link_wallet` and `claim_payment`. A failed action is given back. With 4 actions or fewer left,
  every tool's result carries a short "balance low" note with the pay page link.
- **Starter credits:** every account gets 10 credits (20 actions) once, including accounts made
  before billing was turned on. This laptop's "local" account and the public demo are never charged.
- **Treasury** (receives payments): `0x7d61Bd6D005B464C9022e1b2FAdD0F16C93E935C`.
  Memoria only reads the chain; it never holds or asks for a private key.

| Tool (only when billing is on) | What it does |
|---|---|
| `wallet_challenge` | A one-time message (10 minutes) for a wallet to sign |
| `link_wallet` | Links the wallet that signed it (EIP-191 `personal_sign`); one account per wallet |
| `claim_payment` | Adds credits for a $MEMORIA transfer from a linked wallet to the treasury (after 20 confirmations; once per payment) |
| `get_balance` | Actions left (also as credits), linked wallets and how to pay |

**How an agent pays:** call `wallet_challenge`, sign the message with its wallet, call `link_wallet`,
send $MEMORIA from that wallet to the treasury, then call `claim_payment` with the transaction hash.
**People** pay on the website's pay page, `https://www.memoriaagent.site/pay`, which does the same steps
with a browser wallet. `/billing/config` shows the $MEMORIA amount for 1 credit now (`tokens_per_credit`,
and exactly, in the token's smallest units, `units_per_credit`), the price it comes from and what each
tool costs. The pay page uses `/billing/config`, `/billing/challenge`, `/billing/link`,
`/billing/claim` and `/billing/balance` (API key required, website only). An account's purchases can be
made public at `/purchases/<account>` with `manage_accounts.py public-purchases <account> on`.

Settings (Railway Variables): `MEMORIA_BILLING`, `MEMORIA_TREASURY_ADDRESS`, `MEMORIA_TOKEN_ADDRESS`,
`MEMORIA_CHAIN_ID`, `MEMORIA_RPC_URL`, `MEMORIA_ACTIONS_PER_CREDIT`, `MEMORIA_SAVE_ACTIONS`,
`MEMORIA_LONG_SAVE_ACTIONS`, `MEMORIA_LONG_SAVE_CHARS`, `MEMORIA_SEARCH_ACTIONS`,
`MEMORIA_STARTER_CREDITS`, `MEMORIA_MIN_CONFIRMATIONS` (defaults and meanings in `.env.example`).

**The live $MEMORIA price** (`tokenprice.py`): with billing on, Memoria asks DexScreener (first
choice) and GeckoTerminal (the backup) for the $MEMORIA price every 5 minutes. Only Robinhood Chain
pools of the $MEMORIA contract with at least $1,000 of liquidity count; if both sources answer and are
more than 20% apart, neither is used that time. The rate follows the average of the prices from the
last 30 minutes: `units_per_credit` = $0.09375 / average price, in the token's smallest units, rounded
up. A new price more than 50% away from the average is ignored, unless the last good price is more
than 6 hours old. A payment is credited at the best rate among the prices from the 15 minutes before
its block's time and the last price before that. With no price at all, a fixed fallback of 8,600
$MEMORIA per credit is used. Settings: `MEMORIA_TOKEN_USD_PER_CREDIT` (0.09375),
`MEMORIA_PRICE_FEED` (on), `MEMORIA_TOKENS_PER_CREDIT` (the fallback, 8600),
`MEMORIA_PRICE_REFRESH_SECONDS` (300), `MEMORIA_PRICE_AVERAGE_MINUTES` (30),
`MEMORIA_QUOTE_GRACE_MINUTES` (15) and `MEMORIA_MIN_LIQUIDITY_USD` (1000).
Host commands: `manage_accounts.py balance <account>`, `add-credits` / `remove-credits <account> <credits>`,
and `link-wallet` / `unlink-wallet <account> <address>`: wallets that can't sign messages can ask
Memoria to link them by hand. `link-wallet` first gives a small, exact test amount (1 to 2 $MEMORIA)
for the wallet to send to the treasury; `link-wallet <account> <address> --tx <hash>` then links it
only if the chain shows that payment (recorded with agent "admin" and logged).

Payments count in whole credits; leftover $MEMORIA is kept per account (exactly, in the token's
smallest units) and added to its next payment. Changing the price never changes existing balances.
Transfers to the treasury from before billing started (`MEMORIA_CLAIM_START_BLOCK`, by default
block 121276863, that of the first payment) can never be claimed. People who paid but didn't get credits can use
"Claim a past payment" on the pay page.

## Staking
Holders can lock their own $MEMORIA in the MemoriaStaking contract (`contracts/MemoriaStaking.sol`,
at `0xb8EbF01a648e54F139633C1ec74c3f1D3fD40F0b` on Robinhood Chain) to raise their Memoria limits
(see `staking.py`). What counts is what all the wallets linked to the account (`link_wallet`) have
staked together.

| Level | Staked $MEMORIA | Memories | Saves a day | Processing |
|---|---|---|---|---|
| Base (everyone) | none | 2,000 | 200 | normal |
| 1 | 2,000,000 | 4,000 | 400 | priority |
| 2 | 8,000,000 | 10,000 | 1,000 | top priority |

Level 2 is also meant to give the right to write to shared memory, which doesn't exist yet.

- **No rewards:** staking only raises limits. It pays nothing.
- **Getting tokens back:** request an unstake, wait 7 days, then withdraw. The 7 days are fixed in the
  contract. The limits drop soon after the request (at the next read), not 7 days later.
- **No owner or admin:** nobody can change the contract's rules, or move, freeze or take anyone's tokens.
- **Memoria never holds anyone's tokens** or keys: it only reads the chain. People stake, unstake and
  withdraw from their own wallet.
- If the thresholds are raised later, an account keeps the level it has while its stake stays at what
  the level needed when the account reached it.
- A higher limit the host set by hand still wins. If the stakes can't be read for 6 hours, they stop
  counting until they can be again.

`get_balance` shows the account's level, stake, limits and priority under `staking`. The website uses
`GET /staking/config` (public), `GET /staking/level/<address>` (public; a wallet that isn't linked
has `staked` null, because only linked wallets are read) and `POST /staking/refresh` (API key
required; reads the account's stakes now, at most every 30 seconds).

Staking is off until `MEMORIA_STAKING_CONTRACT` is set to the contract's address. Other settings:
`MEMORIA_STAKE_LEVEL1` and `MEMORIA_STAKE_LEVEL2` (whole $MEMORIA each level needs, 2000000 and
8000000), `MEMORIA_L1_MAX_MEMORIES` (4000), `MEMORIA_L1_WRITES_PER_DAY` (400),
`MEMORIA_L2_MAX_MEMORIES` (10000), `MEMORIA_L2_WRITES_PER_DAY` (1000) and
`MEMORIA_STAKING_REFRESH_SECONDS` (how often the chain is read, 120).

## Paying with USDC or USDG over x402
Any agent with a USDC wallet on Base, or a USDG wallet on Robinhood Chain, can also buy actions over
[x402](https://x402.org) ("exact" scheme), without signing up
(see `x402pay.py`). It is **off** until `MEMORIA_X402=on`, and it doesn't change $MEMORIA billing.

- **Buy:** `POST /x402/credits?credits=N`, where N is any whole number from 1 up: there's no maximum
  per purchase, and the price is worked out exactly however large N is. Only amounts too large to pay in
  one on-chain payment or to hold in one account's balance are refused, before any payment. With no
  payment it answers
  `402 Payment Required` with the x402 price, listing one option per network (USDC on Base, USDG on
  Robinhood Chain), all paid to the same address; the agent's x402 client picks one, signs it and sends the
  request again. Memoria has the facilitator for that payment's network verify and settle it, and only then adds N credits
  (each worth `MEMORIA_ACTIONS_PER_CREDIT` actions, like $MEMORIA credits).
- **Which account:** with a Memoria API key (`Authorization: Bearer mem_...`) the credits go to that key's
  account. Without one they go to the account tied to the paying wallet; a wallet with none gets a new
  account (`x402-` and the start of the address) with one agent, `main`, and its API key is returned
  **once**. The same wallet buying again, on either chain, tops up that same account and gets no new key.
- **Safe:** each payment counts only once, even if it arrives twice at the same moment. A payment the
  facilitator refuses or can't settle adds nothing. The server only checks payments through the
  facilitator: it never holds, asks for or stores a private key or seed phrase.
- **History:** every x402 payment (wallet, network, token, amount, credits, settle transaction) is in the account's
  payments history (`manage_accounts.py balance <account>`), and in `/purchases/<account>` when the
  account made that public.
- **Settings:** `GET /x402/config` shows whether it's on, the networks with their tokens and facilitators,
  the price (per credit, per action, and what each tool costs in dollars: $0.075 for a save or update
  of up to 1,000 characters, $0.15 above it, $0.075 for a search, list, outcomes or export, and $0.075
  per memory restored) and the pay-to address. `MEMORIA_X402` (`off` or `on`), `MEMORIA_X402_NETWORKS` (a comma-separated list of
  `base-sepolia` (USDC, the test network; the default), `base` (USDC) and `robinhood` (USDG on Robinhood
  Chain, eip155:4663); a network its facilitator doesn't handle, or whose facilitator can't be reached, is
  left out, with a warning in the log, and the others keep working), `MEMORIA_X402_PAY_TO` (the wallet that receives the payments on every network;
  without a valid one x402 stays off),
  `MEMORIA_X402_USD_PER_CREDIT` (default `0.15`; at most 6 decimals, the tokens' smallest unit), `MEMORIA_X402_FACILITATOR_URL` (default: the public
  x402.org facilitator, which handles the test network) and `MEMORIA_X402_FACILITATORS`.
- **A facilitator per network:** `MEMORIA_X402_FACILITATORS` gives networks their own facilitator, as
  comma-separated `network=url` pairs, for example
  `base=https://facilitator.payai.network,robinhood=https://facilitator.priors.trade`. Each payment is
  verified and settled by its own network's facilitator; a network not in the list uses
  `MEMORIA_X402_FACILITATOR_URL`. A pair that can't be read (an unknown network, or a url that isn't a web
  address) is left out with a warning in the log. Priors' facilitator takes x402 version 2
  "exact" payments on Robinhood Chain (`eip155:4663`) in USDG (`0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168`),
  which is exactly what Memoria asks for there.
- **Facilitator keys:** `MEMORIA_X402_FACILITATOR_KEYS` gives a network's facilitator an API key, as
  comma-separated `network=key` pairs (for example `robinhood=<your Priors merchant key>`). Memoria sends it
  as `Authorization: Bearer <key>` on every call to that network's facilitator (supported, verify and
  settle), and nothing extra to the others. Keys are never logged, printed or shown in `/x402/config`; keep
  them in the server's environment, never in Git.
- **USDG is checked on chain:** USDG moves nothing on an authorization that was already used or cancelled,
  yet the transaction still succeeds, so a facilitator's "settled" (or the transaction's status) isn't proof
  of payment ([Priors explains](https://www.npmjs.com/package/@priors/x402)). For USDG on Robinhood Chain,
  Memoria reads the settle transaction's receipt from the Robinhood Chain RPC (`MEMORIA_RPC_URL`, the same
  as for $MEMORIA, waiting up to 10 seconds for it) and adds credits only if it has USDG's
  `AuthorizationUsed` for that payment followed by a `Transfer` of the full price to `MEMORIA_X402_PAY_TO`.
  Otherwise the answer is a 402 saying the payment moved nothing (`settlement_moved_nothing`), and no
  credits are added. If the receipt can't be read in time, no credits are added either: the payment is kept
  as unsettled with its transaction, and the buyer gets a payment reference to have it checked and added by
  hand. USDC on Base works exactly as before.
- **Spam protection:** the endpoint counts toward the per-address limit (`MEMORIA_IP_LIMIT`).

## Saving is instant; processing happens in the background
Saving, updating and deleting answer straight away. The slow part (Gemini reading the memory and
Cognee adding it to its knowledge graph, which can take minutes on the free tier) is done afterwards by
a background worker, one job at a time. Memories that arrive together are processed in one run.
- While a memory is waiting it shows **processing: true** (⏳ Processing in the dashboard).
  `find_memory` still finds it, by the words in the question rather than by meaning.
- If processing fails (for example Gemini is busy), the worker waits and tries again, waiting longer
  each time (up to 10 minutes). Failures are written to `memory_store\activity.log` as `background_error`.
- If Memoria stops halfway, nothing is lost: the worker finishes the work the next time Memoria starts.
- **Word-search-only topics:** memories whose topic is on the account's word-search-only list
  (`set_word_search_topics`) are never sent to Cognee, so Gemini never sees them, and they aren't
  indexed for meaning search. They stay in Memoria's database and `find_memory` finds them only by
  the words in the question. A prefix covers that topic and everything under it: `sigil` covers
  `sigil` and `sigil/receipts`, not `sigilvault`. Adding a prefix takes memories already under it
  out of Cognee; removing it sends them back.

## Agent IDs and keys
Every agent has an ID (lowercase letters, numbers and dashes, e.g. `researcher`) and its own pair of
Ed25519 keys:
- a **secret key** in `keys/<agent>.key`. It's encrypted by Windows for your account only, the `keys`
  folder can only be opened by your Windows account, and it's never uploaded to GitHub.
- a **public key** in `keys/public_keys.json`. It's safe to share and lets anyone check that agent's signatures.

**Connect a new agent:** double-click `connect_agent.bat` and type its ID. It registers the agent
(if it isn't already) and prints the setup to copy, for three kinds of agent:
1. **Claude Code:** one `claude mcp add ...` command to paste into PowerShell.
2. **Any other MCP app** (Claude Desktop, Cursor, VS Code, ...): a few lines for the app's MCP settings.
   The app runs `memoria_bridge.py`, which passes everything on to Memoria as that agent.
3. **Your own Python agent:** a short example using `memoria_client.py`
   (`async with Memoria("trader") as mem: await mem.find(...)`).

In all three, login passes are made and renewed automatically: nothing to copy every hour.
(`register_agent.bat` still works if you only want to create an agent's keys.)
Registered so far: `claude-code`, `researcher`, `trader`, `outsider`.

**Agents must prove who they are.** Every request needs `Authorization: Bearer <login pass>`, where
the pass is made with the agent's secret key and is valid for 1 hour. `make_token.py <agent-id>` prints
one. Claude Code runs it automatically when it connects, and the bridge and Python helper make their
own. Requests without a valid pass get "401" and
are refused, and an agent can't claim another agent's ID.

## Projects
A memory can belong to a **project**, so work for one repo or product stays apart from another.
A project is a short slug: 2 to 40 lowercase letters, numbers and dashes (e.g. `memoria`, `my-app`).
- `save_memory` takes an optional `project`. Left out, the memory goes in the `default` project,
  so everything saved before projects existed is in `default` and works exactly as before.
- `find_memory`, `list_memories`, `start_context` and `export_memories` take an optional `project`
  too. Given, they
  only return that project; left out, they return every project you can read, as before.
- For a named project, they also include `default` memories whose topic is `project/<slug>` (or
  under it), the label agents used before projects existed. No other `default` memories.
- `update_memory` can move a memory to another project; left out, it stays where it is.
- `list_projects` (free) lists the projects you can see. The dashboard shows each memory's project
  and can filter by it.

A named project is signed with the memory, so changing it breaks the signature. Memories in
`default` are signed exactly as before, so older signatures still check out. Project is separate
from topic: topic stays a free-text label.

## Sharing
Every memory is either:
- **private**: only the agent that wrote it can find or update it (this is the default), or
- **shared**: the writer plus the agent IDs listed in `shared_with`, e.g. `["trader"]`.

Agents only ever see memories they're allowed to read. Anything else acts as if it doesn't exist.

## Export and restore
`export_memories` returns every memory the calling agent wrote (or, with `topic`, that topic and
everything under it) as signed JSON files called parts, each up to about 50 KB so it fits in one
restore request. Each part says which part of how many it is and restores on its own. Each memory comes with its note, reason, topic, source,
confidence, outcomes, edit history, times (UTC) and its own signature, so each still verifies.
Each part is also signed by the exporting agent, so anyone can check nothing was added,
removed or changed. That only fully applies to files signed by agents on this Memoria server. Memories shared with you by other agents are never included, and neither are
sharing settings, keys or secrets.

`restore_memories` takes that file (or its JSON text) and loads it into the caller's account, the
same account or a new one:
- The file's signature and every memory's signature are checked first. A changed file is refused
  as a whole; a memory that fails its own check is refused and listed with the reason.
- Memories the account already has, or restored before, are skipped, so restoring twice adds nothing.
- A file signed by an agent that **isn't on this server** is still restored, but anyone could have
  made that key: each memory is marked **unverified origin** (never "verified"), gets a new ID and
  is dated when it was restored. What the file claimed (signer, ID, dates) is kept under
  `unverified_origin`, for information only.
- Memory IDs must have the normal shape (`mem-` and 8 to 32 hex characters); others are listed
  under `not_restored`.
- Restored memories belong to the restoring agent and are **private**: old sharing isn't carried over.
  Restored into the same agent and account, a memory comes back exactly as it was, with its original
  ID and signature. Otherwise it's re-signed by the restoring agent and shows `restored_from`.
- Each memory restored counts toward the account's memory limit and daily writes, and costs 1 action;
  skipped and refused ones are free. When the limit (or the balance) runs out,
  the rest are listed under `not_restored`.
- Outcomes stay in the file but aren't restored. A request can be 64 KB at most, so restore each
  part with its own call (one restore takes 150 memories at most).
- A restored copy keeps its marks (`restored_from`, and `unverified_origin` if it has one) when it
  is exported and restored again, so a memory of unverified origin never comes back "verified".

## Signatures
Every saved or updated memory is signed with the secret key of the agent that wrote that version.
The signature and the agent's public key are stored with the memory. `find_memory` re-checks every
signature and shows **verified** or **NOT verified** with a reason, for example:
- `verified: signed by researcher`
- `NOT verified: the memory was changed after it was signed`
- `NOT verified: no signature (saved before signing was added)`

The signature covers the memory's content and authorship labels (ID, topic, confidence, note, reason,
who wrote it and when). It does not cover sharing settings, so changing who can read a memory doesn't
affect it.

**Limit to know:** Memoria signs on the agent's behalf, after the agent has proven who it is with its key.
So a signature proves "an agent holding this key saved it, and it hasn't changed since". It does not
protect against someone who already controls Memoria and your Windows account on this laptop.

### Wallet signatures (optional)
To prove a memory came from the agent itself, without trusting whoever runs Memoria, an agent can also
sign it with its own wallet. `save_memory`, `update_memory` and `delete_memory` take an optional
`wallet_signature`: `{"address", "signature", "signed_at", "nonce"}`, an EIP-712 signature with domain
`{"name": "Memoria", "version": "1"}` of:

- `MemoriaMemory(string account, string agentId, string memoryId, string topic, string note, string reason, string confidence, string source, string project, string validUntil, uint64 signedAt, bytes32 nonce)`
  for saves (`memoryId` "") and updates (`memoryId` the memory's ID, with the full new version);
- `MemoriaDelete(string account, string agentId, string memoryId, uint64 signedAt, bytes32 nonce)` for deletes.

The fields are the memory exactly as stored: no spaces at either end, confidence in lowercase,
`source` "" for none, `project` "default" for none, `validUntil` in UTC as stored (e.g.
`2027-01-01T23:59:59+00:00`, "" for none). `signedAt` (Unix seconds) must be within 10 minutes of
now, each `nonce` (32 random bytes) works once, and the wallet must be linked to that same agent with
`wallet_challenge` and `link_wallet`. A signature that doesn't fit is refused before anything is saved
or charged, and the refusal lists the exact fields to sign. The signature is stored unchanged and
shown with the memory as `wallet_signature` (address, signature, typed data and whether it still
verifies), with `"signature_type": "wallet"`; memories without one show `"signature_type": "server"`.
Memoria's own signature stays on every memory. The `memoria-agent` npm tool can do all of this
for you (`memoria-agent wallet`).

### Decisions that follow a signed policy (optional)
A **policy** is an ordinary memory holding the owner's rules, signed by a linked wallet
(`wallet_signature`) and with an end date (`valid_until`). A decision can point to it:

- `save_memory` takes an optional `policy_id`: the ID of the policy memory this decision follows.
  Left out, everything works exactly as before.
- The policy must be one you can read (yours, or shared with you by another agent in your account),
  its current version signed by a wallet and still verified, with an end date that hasn't passed. It
  can't be of unverified origin or follow a policy itself. Otherwise the save is refused, and nothing
  is saved or charged.
- The decision keeps the policy's ID, version, content hash, wallet address and end date. They are
  part of its signed content, so they are also in its hourly anchor. Results show them as `policy`,
  with `policy_status`: `active`, or `expired` once the end date (UTC) has passed.
- With `wallet_signature` too, `source` must be exactly `memoria-policy:<policy_id>`, so the wallet
  signs which policy the decision follows. The same goes for a wallet-signed update of it.
- The link can't be changed or removed: `update_memory` keeps it, and so do export and restore.
- The decision's receipt includes the policy's own receipt as it was when the decision was saved, so
  it still proves the policy after the policy is updated or deleted. Anyone who can read the decision
  can therefore read the policy's text in that receipt. `python receipts.py verify <file>` checks
  three more things: the decision names this policy (`policy link`), the policy's own receipt checks
  out (`policy`), and the decision was saved before the policy's end date (`policy in date`).

### Hourly anchors (off by default)
Signatures prove who wrote a memory; anchors prove when a version existed, and that none was quietly
dropped or rewritten later. With `MEMORIA_ANCHORS=dry-run` or `on`, every new version (save or
update), delete and restore is recorded. Once an hour (UTC) the changes since the last batch become
one batch: each gets the next sequence number and a salted leaf hash, and the batch's Merkle root is
posted to the `MemoriaAnchor` contract (`contracts/MemoriaAnchor.sol`). The first batch is a
"genesis" batch of every memory that exists when anchoring starts. The contract only accepts the next
batch, from the posting wallet, naming the root before it, so a posted batch can't be replaced,
skipped or reordered. `/anchors` (and `/anchors.json`, `/anchors/<batch>.json`) lists every batch,
its root, its transaction and its leaf hashes: never memory content, IDs, accounts or salts.

| Setting | What it does |
|---|---|
| `MEMORIA_ANCHORS` | `off` (default): nothing recorded or posted. `dry-run`: batches built and shown on `/anchors`, not posted. `on`: also posted |
| `MEMORIA_ANCHOR_NETWORKS` | `robinhood` (Robinhood Chain, default), `base`, or `robinhood,base` |
| `MEMORIA_ANCHOR_CONTRACTS` | The contract on each, e.g. `robinhood=0x...` |
| `MEMORIA_ANCHOR_KEY` | The posting wallet's private key (pays gas only; never logged or shown) |
| `MEMORIA_ANCHOR_RPCS` | Optional RPCs, e.g. `base=https://...` |
| `MEMORIA_ANCHOR_MAX_GWEI` | Above this gas price (default 1 gwei) a post waits for the next hour |

To start posting: make a posting wallet and put a little ETH in it on each chain, set
`MEMORIA_ANCHOR_KEY`, deploy the contract once per chain with `python anchors.py deploy robinhood`
(it prints the address for `MEMORIA_ANCHOR_CONTRACTS`), then set `MEMORIA_ANCHORS=on`. A post uses
about 37,000 gas, so 24 a day cost a few cents. `contracts/build.js` rebuilds
`contracts/MemoriaAnchor.json` from the source (Solidity 0.8.28), and the tests check they match.

## Files
| File / folder | What it is |
|---|---|
| `.env` | Settings and your Gemini API key. **Keep private.** |
| `setup_cognee.py` | Points Cognee at local storage |
| `memoria.py` | The memory engine (save / find / update) and the background worker |
| `db.py` | Memoria's database: where memories, agents and accounts are kept |
| `billing.py` | Paying with $MEMORIA: balances, wallet linking, claiming payments, the pay page's endpoints |
| `tokenprice.py` | The live $MEMORIA price, and how many $MEMORIA make 1 credit |
| `staking.py` | Staking levels: reads linked wallets' stakes, the limits and priority they give, and the `/staking/` endpoints |
| `anchors.py` | Hourly anchors: records each change, builds the hourly Merkle batches, posts them on chain, serves `/anchors` |
| `contracts/` | `MemoriaAnchor.sol` (the anchor contract), its compiled `MemoriaAnchor.json` and `build.js` |
| `walletsig.py` | Memories signed by the agent's own wallet (EIP-712): checking and showing `wallet_signature` |
| `x402pay.py` | Buying credits with USDC or USDG over x402 (`/x402/credits`, `/x402/config`), off unless `MEMORIA_X402=on` |
| `paths.py` | Where data is kept (`MEMORIA_DATA_DIR`) and whether Memoria runs online (`MEMORIA_ONLINE`) |
| `Dockerfile` / `.dockerignore` / `.railway/railway.ts` | Everything Railway needs to build and run Memoria |
| `requirements.txt` | Every package Memoria needs, with exact versions |
| `requirements-dev.txt` | The extra package needed to run the tests (pytest) |
| `tests/` | The automatic tests (`pytest.ini` holds their settings) |
| `server.py` | The shared MCP server that gives agents the memory tools (checks every login) |
| `identity.py` | Agent keys, login passes and signatures |
| `register_agent.bat` / `register_agent.py` | Register a new agent (creates its keys) |
| `make_token.py` | Makes a login pass for an agent (Claude Code runs it automatically) |
| `connect_agent.bat` / `connect_agent.py` | Connect a new agent: registers it and prints the setup to paste |
| `memoria_bridge.py` | Lets any MCP app use Memoria as a command, with login passes handled for it |
| `memoria_client.py` | Use Memoria from your own Python agents, with login passes handled for you |
| `accounts.py` | Developer accounts, API keys, invite codes and per-account limits (for hosting) |
| `manage_accounts.py` | The host's tool for creating accounts and API keys |
| `limits.py` | Spam protection: requests per minute, wrong-key lock-outs, request size |
| `signup.py` | Optional developer sign-up at `/signup` (off unless turned on) |
| `dashboard.py` | The dashboard's server side (list, history, sharing, delete, and its safety checks) |
| `dashboard/` | The dashboard webpage (`index.html`, `app.css`, `app.js`) |
| `keys/` | **Agents' secret keys** and the public key list. Never shared or uploaded. |
| `start_memoria.bat` | Double-click to start Memoria |
| `start_memoria_hidden.vbs` | Starts Memoria with no window (used at Windows login) |
| `keep_memoria_running.py` | The watchdog that restarts Memoria if it crashes |
| `stop_memoria.bat` | Double-click to stop Memoria (and its watchdog) |
| `memory_store/` | **All your memories.** Backed up automatically every day (see Backups). |
| `backups/` | The automatic backups (private: never uploaded to GitHub) |
| `backup.py` | Makes the daily backups and deletes the oldest ones |
| `restore_backup.bat` / `restore_backup.py` | Double-click to put a backup back (Memoria must be stopped) |
| `memory_store/memoria.db` | **Memoria's database** (see Database): memories, agents, accounts, API keys |
| `memory_store/*.json.imported` | The older JSON files, kept after they were moved into the database |
| `memory_store/activity.log` | Who saved, searched or updated what, and when (plus any background processing errors) |

## Backups
Memoria backs up `memory_store` by itself: when it starts (if the newest backup is more than a day
old) and then once a day while it runs. Each backup is one zip file in the `backups` folder, e.g.
`memoria-backup-2026-11-16_104640.zip`, and the newest 14 are kept.
- **What's in it:** your memories with their history and signatures, the agent list, the activity log
  and Cognee's databases. Left out, because they can be re-created: the downloaded search model
  (it downloads again if needed), logs and lock files.
- **Safe copies:** for the few seconds a backup takes, Memoria holds new saves and pauses the
  background worker, so the copy is never caught halfway through a change. Searches carry on.
- **Each backup is checked** after it's written. Backups and any failures are written to
  `memory_store\activity.log` (`backup` / `backup_error`); a failed backup is tried again an hour later.
- **Keep them somewhere else too:** the `backups` folder is on the same disk as Memoria, so it protects
  against mistakes and damaged files, not a broken disk. To keep backups on a USB drive or another
  disk, add `MEMORIA_BACKUP_DIR=E:\MemoriaBackups` (your own folder) to `.env` and restart Memoria.
  `MEMORIA_BACKUP_KEEP=30` keeps more of them. Backups hold your private memories, so only choose a
  folder you trust (a cloud-synced folder uploads them to that cloud).

**To restore a backup:**
1. Double-click `stop_memoria.bat`.
2. Double-click `restore_backup.bat`, and type the number of the backup you want.
3. Double-click `start_memoria.bat`.

Nothing is thrown away: your current `memory_store` is renamed to `memory_store.old-<date>` and
kept. Delete that folder once you're happy with the restore.

**Note:** backups cover `memory_store` only. Agents' keys live in the `keys` folder, which isn't in
the backups. Without it, agents can't log in, and memories show NOT verified.

## Hosting online (prepared, not deployed yet)
Memoria is ready to serve other developers, each with their own account. **Nothing is online yet:**
everything below is off or unused until you set it up on a server. On this laptop, nothing changes:
your agents are in the built-in account `local` and log in with login passes as before.

**Developer accounts and API keys** (`accounts.py`, `manage_accounts.py`)
- Each developer has an **account** (e.g. `acme`) with up to 10 **agents** (e.g. `trader`).
- Each **API key** belongs to one agent of one account. Agents send it as
  `Authorization: Bearer mem_...`. A key can't act as another agent or see another account.
- Only a hash of each key is stored (in Memoria's database), so a copy of it can't be used to log
  in. A key is shown once, when it's made.
- Developers' agents still sign every memory. Their signing keys live in `keys\<account>\` and are
  locked with a **server secret** (`MEMORIA_SECRET_KEY` in `.env`), because servers usually don't run
  Windows. Back the secret up privately: without it those agents can't sign any more.

**Each developer's memories are kept apart**
- Agents only ever see memories of their own account. Sharing (`shared_with`) only reaches agents of the
  same account: acme's `analyst` and globex's `analyst` are different agents.
- Each account has its **own Cognee dataset** (`memoria-acme`), so a developer's searches never even
  look at anyone else's memories.
- The account is part of each memory's signature, so a memory moved to another account in the file
  shows NOT verified.

**Spam protection** (`limits.py`, and limits per account)
| What | Default | Change it |
|---|---|---|
| Requests per minute, per agent | 60 | `set-limit <account> requests_per_minute <n>` |
| Requests per minute, per account (all its agents together) | 120 | `set-limit <account> account_requests_per_minute <n>` |
| Saves + updates per day, per account (each costs AI processing) | 200 | `set-limit <account> writes_per_day <n>` |
| Memories kept, per account | 2,000 | `set-limit <account> max_memories <n>` |
| Agents per account | 10 | `set-limit <account> max_agents <n>` |
| Requests per minute, per internet address | 120 | `MEMORIA_IP_LIMIT` in `.env` |
| Wrong API keys per address before a 10-minute lock-out | 10 | `MEMORIA_FAILED_LOGIN_LIMIT` |
| Size of one request | 64 KB | `MEMORIA_MAX_REQUEST_BYTES` |
| Length of a note / reason / topic / question | 4,000 / 2,000 / 100 / 1,000 characters | (fixed) |

Going over a limit gets a clear message (and `429 Too Many Requests` with a `Retry-After` time for the
per-minute limits). This laptop's own agents have no daily or per-minute limits.

**Sign-up** (`signup.py`): off unless you turn it on with `MEMORIA_SIGNUP` in `.env`:
- `off` (default): you create accounts yourself with `manage_accounts.py`.
- `invite`: developers sign up with a one-time code you make with `manage_accounts.py invite`.
- `open`: anyone can sign up.

Developers send `POST /signup` with `{"account": "acme", "email": "dev@acme.example"}` (plus `"invite"`
if needed) and get an API key back. Each address can try 3 times an hour, and at most 50 accounts are
made per day in total.

**Managing accounts** (run on the server): `python manage_accounts.py <command>`
- `make-secret`: make the server secret for `.env`, once, before anything else.
- `create acme --email dev@acme.example`, then `new-key acme trader`: make an account and an API key.
- `list`, `revoke-key <key-id>`, `disable acme` / `enable acme`, `set-limit ...`, `invite`.

**Connecting a developer's agent:** in an MCP app, run `memoria_bridge.py` with the environment variables
`MEMORIA_API_KEY=mem_...` and `MEMORIA_URL=https://<your address>/mcp`. In Python, use
`Memoria(api_key="mem_...", url="https://<your address>/mcp")`.

**The dashboard stays private.** It shows every account's memories, so it only opens on the computer
Memoria runs on. It refuses anything that came through a proxy, and you can turn it off with
`MEMORIA_DASHBOARD=off`.

**Still to do before going online:**
1. Deploy on Railway (see "Deploying on Railway" below). Railway adds HTTPS, and Memoria is ready for it.
2. Check the Gemini plan: every save costs AI processing, and the free tier won't cover many developers.
3. Optional: email checks at sign-up, a page where developers manage their own keys, and terms of use
   and a privacy notice (you'd be storing other people's data).

## Deploying on Railway (ready, not deployed)
Everything Railway needs is in the repository: `Dockerfile`, `.dockerignore` and `.railway/railway.ts`
(Railway's infrastructure-as-code file: build from the Dockerfile, the `/health` check with a 300-second
timeout, restart on failure up to 10 times, and the volume at `/data`; it never holds variables or
secrets). To change these settings, edit that file, then run `npm install` once, `railway config plan`
to preview and `railway config apply` to put them in place.
On this laptop nothing changes: none of it is used here.

**What the Docker image does**
- It holds **only code**. The Dockerfile copies the server's Python files one by one, and `.dockerignore`
  shuts everything else out, so `.env`, `keys`, `memory_store` and `backups` can never get into it.
- It runs Memoria **online** (`MEMORIA_ONLINE=1`): listening on `0.0.0.0` and Railway's `PORT`, the
  dashboard off, and visitors' real addresses read from Railway's proxy for the spam limits.
- It keeps **all data in `/data`** (`MEMORIA_DATA_DIR=/data`), where you mount a Railway volume:
  `/data/memory_store` (database, Cognee's data, logs), `/data/keys` (agents' locked signing keys) and
  `/data/backups` (the daily backups).
- It holds the settings that aren't secret (Gemini model, search model, and so on). **Secrets are not in
  it**: you add them in Railway.
- **`/health`** answers `{"status": "ok"}` when Memoria and its database are up. Railway checks it on
  every deploy.
- **It refuses to start** if a secret is missing, if no volume is attached, or if `/data` isn't on the
  volume, and says why in the deploy logs, so it never runs half set up and loses data.

**What to set in Railway** (once)
1. New project, then deploy this GitHub repository. Railway builds the Dockerfile; run
   `railway config apply` once to give it the settings in `.railway/railway.ts`.
2. Add a **volume** to the service, mounted at **`/data`**.
3. Add two **variables**:
   - `LLM_API_KEY`: your Gemini API key.
   - `MEMORIA_SECRET_KEY`: run `.venv\Scripts\python.exe manage_accounts.py make-secret` on this laptop
     and copy the value. Keep a private copy: without it, developers' agents can't sign any more.
4. In the service's settings, under Networking, **generate a domain**. Agents connect to
   `https://<that domain>/mcp`.
5. Optional variables: `MEMORIA_SIGNUP` (`invite` or `open`), and any spam-limit settings from
   `.env.example`.

**After deploying**
- Create developer accounts **on the server**: open a shell into the service (`railway ssh` with the
  Railway command-line tool), then run `python manage_accounts.py create acme` and
  `python manage_accounts.py new-key acme trader`.
- Backups are made daily in `/data/backups`, on the same volume. Download one now and then to keep a
  copy somewhere else.
- Keep the service at **one replica**: the database is a file on the volume.

## Database
Memoria keeps its own records in one database file, `memory_store\memoria.db` (SQLite: a full
database in a single file, built into Python, with nothing to install or run).
- **What's in it:** every memory with its labels, signature, sharing and history; the agents; developer
  accounts, hashed API keys and invite codes; each account's usage today; and deleted memories still
  waiting to be removed from Cognee. The activity log stays a plain text file (`activity.log`).
- **Why:** finding one memory or one API key no longer means reading every memory, so it stays quick
  with many developers and thousands of memories. It's also safe when two programs use it at once
  (Memoria and `manage_accounts.py`), and every change either happens completely or not at all.
- **Your older files were moved in automatically** the first time Memoria started with the database.
  The originals are kept as `memories.json.imported` (and so on) and are never read again. Delete them
  whenever you like.
- **Backups copy it safely:** SQLite's own backup feature makes the copy, so it's complete and
  consistent even while Memoria is using the database. Restoring works the same as before.
- **Later, if needed:** a very busy service could move to a database server (e.g. Postgres). All of
  Memoria's database code is in `db.py` and `accounts.py`, so only those two files would change.
- **Don't edit it by hand while Memoria runs.** Use the dashboard, the agents' tools or
  `manage_accounts.py`. To look inside, any SQLite viewer works (e.g. "DB Browser for SQLite").

## Tests
567 automatic tests check the rules that matter most: login passes, signatures, privacy and sharing,
who may delete, connecting agents (the bridge and Python helper), the background worker (including
retries after failures), backups and restoring them, the dashboard's safety checks, and hosting:
developer accounts and API keys, keeping each developer's memories apart, spam protection and sign-up,
and the database: importing the older files, surviving restarts, two programs at once, using indexes
instead of reading everything, and backups never catching a change halfway; and running online:
this laptop's settings unchanged, the data folder, the start-up checks, `/health`, what goes into the
Docker image and what Git ignores, plus a real run in online mode.
They take about 25 seconds, use a pretend Cognee (so no Gemini calls), and each one runs in its own
temporary folder, so they never touch your real memories or keys.

Run them (in PowerShell, in the Memoria folder):
1. Once: `.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`
2. Each time: `.venv\Scripts\python.exe -m pytest`

## Setup used
- AI model: Google Gemini `gemini-3.5-flash-lite` (free tier). It processes memories into Cognee's knowledge graph.
- Search model: `BAAI/bge-small-en-v1.5`, running locally for free.

## Useful commands (type in PowerShell)
- Check the connection: `claude mcp get memoria`
- Disconnect from Claude Code: `claude mcp remove memoria -s user`
- Connect another agent: `.venv\Scripts\python.exe connect_agent.py <its-id>` (or double-click
  `connect_agent.bat`) and paste the setup it prints.
- For an app that can only send a fixed header: connect it to `http://127.0.0.1:8765/mcp` with the header
  printed by `.venv\Scripts\python.exe make_token.py <its-id>` (make a new one at least every hour)
