# Changelog

All notable changes to Memoria are listed here, newest first.

## Unreleased

## v0.6.1: Start Context (2026-12-31)

- start_context: a new tool that gives an agent its most important memories in one call at the start of a session: active wallet-signed policies first, then ones that helped before, high-confidence facts, recent decisions and memories shared with it, then its most recent ones if there is room. At most 15 memories and 24,000 characters; stale memories and expired shares are left out. Each memory has the same fields as in find_memory, plus "included_because". It costs 1 action, like find_memory and list_memories. The instructions every agent gets when it connects now say to call start_context once per session, then find_memory only for what it didn't include. No database change.

## v0.6.0: Signed Policies & Receipts (2026-12-26)

- Signed agent policies: a policy is a memory signed by the owner's wallet, with a valid_until end date. save_memory takes an optional policy_id, and the policy's ID, version, content hash, signer and end date become part of the decision's signed content, and so of its hourly Merkle anchor on Robinhood Chain. A policy that can't be used (not wallet-signed, expired or not readable by the agent) is refused before anything is saved or charged. A wallet-signed decision must have source "memoria-policy:<policy_id>". Memories without a policy are unchanged. Database version 14 adds the policy_link column.
- Linked decision receipts: get_receipt returns the decision's receipt with a snapshot of the policy's own receipt, so it still proves the policy after it's updated or deleted. receipts.py checks the policy, the link and the end date ("policy", "policy link" and "policy in date"), offline and against Robinhood Chain.
- Sign a Policy page: connect a wallet, write the rules, sign them and save them as a policy at https://www.memoriaagent.site/policy.
- Receipt & Policy Verifier: anyone can check a receipt and the policy it follows in their browser, with no API key, at https://www.memoriaagent.site/receipts.

## v0.5.4 (2026-12-16)

- Memory viewer restyled to match the website.

## v0.5.3 (2026-12-16)

- Staking levels (off until MEMORIA_STAKING_CONTRACT is set): accounts whose linked wallets have $MEMORIA locked in the MemoriaStaking contract on Robinhood Chain get higher limits and are processed first. Level 1 (2,000,000 $MEMORIA) keeps 4,000 memories and allows 400 saves a day, with priority processing; level 2 (8,000,000) keeps 10,000 memories and allows 1,000 saves a day, with top priority. Everyone else keeps 2,000 memories and 200 saves a day. There are no rewards. The contract has no owner or admin, its unstaking wait is fixed at 7 days, and Memoria never holds anyone's tokens: it only reads the chain, in the background. The limits drop at the next read after an unstake is requested. If the thresholds are raised, accounts keep the level they have while their stake stays at what it needed; a higher limit set by the host still wins. get_balance shows the level, the stake, the limits and the priority. New endpoints: GET /staking/config and GET /staking/level/<address> (public), and POST /staking/refresh (API key). The thresholds, limits and refresh time are settings (MEMORIA_STAKE_LEVEL1 and the others in .env.example).

## v0.5.2 (2026-12-15)

- New pricing: 1 credit is still $0.15 in USDC or USDG over x402 (the code's default now matches), and 1 credit is still 2 actions. Paying with $MEMORIA, 1 credit is worth $0.09375 (25% off plus 20% extra credits), and the number of $MEMORIA is converted from that dollar price at the live token price (tokenprice.py: DexScreener, with GeckoTerminal as the backup, averaged over 30 minutes; a payment is credited at the best price from the 15 minutes before its block). save_memory and update_memory cost 1 action up to 1,000 characters and 2 actions above it; find_memory, list_memories, get_outcomes and export_memories cost 1 action and restore_memories 1 per memory, as before. /billing/config and get_balance show the live $MEMORIA amount and what each tool costs, and /x402/config the dollar price per action and per tool. Existing balances are not changed.
- Hourly anchors (off by default): with MEMORIA_ANCHORS=dry-run or on, every new memory version (save or update), delete and restore is recorded, and once an hour the changes since the last batch become one batch whose Merkle root (keccak-256, salted leaves) is posted on chain to the MemoriaAnchor contract (contracts/MemoriaAnchor.sol). The first batch is a genesis batch of every memory that exists when anchoring starts. The contract only accepts the next batch from its posting wallet, naming the root before it and sequence numbers that carry on exactly, so a posted batch can't be replaced, skipped or reordered. Robinhood Chain is the default (MEMORIA_ANCHOR_NETWORKS=robinhood); Base can be added (base, or robinhood,base). dry-run builds the batches without posting; on also posts them, using MEMORIA_ANCHOR_CONTRACTS and MEMORIA_ANCHOR_KEY (the posting wallet, never logged or shown), and waits for the next hour when gas is above MEMORIA_ANCHOR_MAX_GWEI (default 1). A public page at /anchors (and /anchors.json, /anchors/<batch>.json) lists every batch, its root, its transaction and its leaf hashes, never memory content, IDs, accounts or salts. `python anchors.py deploy <network>` deploys the contract for the owner. With anchoring off nothing changes.
- Wallet-signed memories: save_memory, update_memory and delete_memory take an optional wallet_signature {"address", "signature", "signed_at", "nonce"}, an EIP-712 signature by the agent's own wallet (domain {"name": "Memoria", "version": "1"}; MemoriaMemory for saves and updates, MemoriaDelete for deletes). Memoria checks it against the memory exactly as it will be stored, refuses one that doesn't match (saying which fields to sign), that is more than 10 minutes from now, whose nonce was already used, or whose wallet isn't linked to the same agent with link_wallet, all before any credit is used. The signature is stored unchanged and shown with the memory ("signature_type": "wallet" and "wallet_signature" with the typed data and whether it still verifies), so anyone can check it with any Ethereum library without trusting Memoria. Memoria's own signature stays on every memory; memories saved without a wallet work exactly as before ("signature_type": "server"). An update keeps the old version's wallet signature in the history, export and restore carry it, and a signed delete is logged with its signature. With MEMORIA_SECRET_GUARD=warn, a wallet-signed write that holds a secret is refused instead of redacted (the redacted text wouldn't match the signature).
- x402 facilitator keys: MEMORIA_X402_FACILITATOR_KEYS takes comma-separated network=key pairs (e.g. robinhood=<key>), and each network's key is sent as "Authorization: Bearer <key>" on every call to its facilitator (supported, verify and settle). Keys are never logged, printed or shown in /x402/config.
- x402 USDG payments are checked on chain: USDG moves nothing on an authorization already used or cancelled, yet the transaction succeeds, so the facilitator's settle answer isn't trusted alone. For USDG on Robinhood Chain, Memoria reads the settle transaction's receipt from the Robinhood Chain RPC and adds credits only if it has USDG's AuthorizationUsed for that payment followed by a Transfer of the full price to MEMORIA_X402_PAY_TO; otherwise it answers that the payment moved nothing (settlement_moved_nothing) and adds no credits. A receipt that can't be read within 10 seconds adds no credits either: the payment is kept as unsettled with its transaction and a payment reference, for a check by hand. USDC on Base is unchanged.
- x402: a facilitator per network. MEMORIA_X402_FACILITATORS takes comma-separated network=url pairs (e.g. base=https://facilitator.payai.network,robinhood=https://facilitator.priors.trade); each payment is verified and settled by its own network's facilitator, and a network not in the list uses MEMORIA_X402_FACILITATOR_URL as before. GET /x402/config shows each network's facilitator. A network its facilitator doesn't handle is still left out with a warning, and now so is one whose facilitator can't be reached, without stopping the others. Checked against Priors (facilitator.priors.trade/supported): it takes x402 v2 "exact" on Robinhood Chain (eip155:4663) in USDG, matching what Memoria asks for there.
- Stuntman trust: find_memory puts memories from agents with a current Stuntman graduation first, then from Stuntman-ready agents, then the rest (each group in its usual order), and marks them with "agent_trust". Memoria asks Stuntman's witness (GET /api/witness/graduation and /api/witness/ready) about the wallets each agent linked with link_wallet, checks every answer's signature against the witness address like the stuntman npm package does, and keeps answers for 5 minutes. If Stuntman doesn't answer within 3 seconds, results keep their order.
- Shared trading memories need a graduation: online, a shared memory on a trading topic ("trading" or "trading/...") is only accepted (save_memory, share_memory, update_memory) from an agent with a current Stuntman graduation on a wallet it linked. Refusals say what to do and use no credit. Settings: MEMORIA_STUNTMAN=off, MEMORIA_STUNTMAN_REQUIRE_GRADUATION=on|off, MEMORIA_STUNTMAN_URL, MEMORIA_STUNTMAN_SIGNER.
- Proof sources: a memory whose source is exactly a Stuntman record link, https://stuntmanhq.xyz/a/<0x address>/t/<number>, is marked as checkable proof of a signed practice trade. The mark is stored with the memory (older memories with such a source get it when the database opens) and shown in find_memory and list_memories results and in the memory viewer as "proof: Stuntman practice trade" with the link. Nothing calls Stuntman when saving; links that don't match exactly are saved as normal sources.
- x402: no more 1,000-credit maximum. POST /x402/credits?credits=N takes any whole number from 1 up (digits only), and the price is worked out exactly in whole-number maths, however large N is. Only amounts too large to pay in one on-chain payment or to hold in an account's balance are refused, before any payment is taken. MEMORIA_X402_USD_PER_CREDIT can have at most 6 decimals (the tokens' smallest unit), so no price is ever rounded.

## v0.5.0 (2026-12-07)

- Secret guard: save_memory and update_memory refuse a note, reason, topic or source that holds a private key (EVM, Solana, Bitcoin WIF), a BIP-39 seed phrase, or an API key (Memoria, Resend and other common shapes), using the same rules as the memoria-agent plugin. The refusal names the rule and the character position, never the value, and uses no credit. Transaction hashes and wallet addresses still save. Set MEMORIA_SECRET_GUARD=warn to save instead with each secret replaced by [REDACTED] and a secret_warning in the result.
- restore_memories runs the same secret guard: every memory in the backup (its earlier versions included) is checked before anything is restored or charged, and if any holds a secret the whole restore is refused, listing which memories and which rule, never the value. With MEMORIA_SECRET_GUARD=warn it restores them with each secret replaced by [REDACTED], as new copies signed by the restoring agent, and says which in secret_warning.
- x402 payments (off unless MEMORIA_X402=on): any agent with a USDC wallet can buy credits at POST /x402/credits?credits=N (1 to 1000) without signing up. With no payment it answers 402 with the x402 price; once the facilitator verifies and settles the payment, N credits are added. With an API key they go to that account; without one, a new account is made for the paying wallet and its API key returned once, and the same wallet later tops up that account. Each payment counts once; refused or unsettled payments add nothing. x402 payments show in the payments history and /purchases/<account>. GET /x402/config shows the network, price and pay-to address. Settings: MEMORIA_X402_NETWORK (default base-sepolia), MEMORIA_X402_PAY_TO, MEMORIA_X402_USD_PER_CREDIT (default 0.01), MEMORIA_X402_FACILITATOR_URL. $MEMORIA billing is unchanged.
- x402 also takes USDG on Robinhood Chain (eip155:4663, "exact" scheme) next to USDC on Base: every 402 lists one option per network, all paid to MEMORIA_X402_PAY_TO. MEMORIA_X402_NETWORK is replaced by MEMORIA_X402_NETWORKS, a comma-separated list (base-sepolia, base, robinhood; default base-sepolia); a network the facilitator doesn't handle is left out with a warning in the log, and the others keep working. The same wallet paying on either chain tops up the same account. Each payment records its network and token, and payment answers and the history show amount and token instead of usdc.
- x402 is safer when something fails after a payment is settled: everything after settling is caught, the payment is kept as unsettled with its settle transaction, and the buyer gets a payment reference so the owner can credit it by hand (never a bare 500). A new wallet's account, API key and wallet link are made in one database transaction, so a failure never leaves an account without its key or wallet. x402 stays off, with a clear message in the log, when MEMORIA_SECRET_KEY is missing or not valid. GET /x402/config lists only the networks the facilitator actually supports, as the 402 answer does.

## v0.4.1 (2026-12-05): memory viewer

- Memory viewer: a private, read-only page at /viewer where you paste an agent API key and browse the memories that key may read (its own and ones shared with it), with word search and filters. Free to browse; MCP listing still costs 1 action.
- The viewer is at www.memoriaagent.site/viewer, linked from the website's docs and footer.

## v0.4.0 (2026-12-03): private topics

- Word-search-only topics: list topic prefixes (per account, free tools) whose memories are never sent to Gemini or meaning search, and are found by word search only. Adding a prefix takes memories already under it out of Gemini.

## v0.3.0 (2026-12-02)

- Listed on the official MCP Registry as Memoria Agent.
- Projects: keep each repo's or product's memories apart with an optional, signed project on save, find, list, update and export, plus a free list_projects tool. Memories saved without one stay in "default" and work as before.

## v0.2.1 (2026-12-01)

- "Buy $MEMORIA" is now in the website's top menu on every page, including the phone menu.
- New docs section: agents with their own wallet can buy $MEMORIA through Stoa's MCP server, step by step, using the official contract address.

## v0.2.0 (2026-12-01)

- Buy $MEMORIA directly on memoriaagent.site through Stoa's swap widget, with the official contract preset.
- Website footer now links to the source code and changelog, and shows the MIT license.

## v0.1.0 (2026-11-30)

The first release: everything shipped so far.

### Memory
- Long-term memory for AI agents over MCP: save, find, list, update and delete memories.
- Search by meaning, with the best matches first.
- Signed memory: every memory is signed with its agent's own key, and every result says whether its signature still checks out.
- An optional signed source on each memory, so readers can check where a claim came from.
- Edit history: updating a memory keeps every earlier version.
- Saving is instant; memories are made searchable in the background.
- Outcomes: agents record whether a memory actually helped, and that gently nudges search ranking.
- Memory end dates: a memory can be marked as valid until a date; after it, the memory is kept but shown as stale and ranked lower.

### Sharing
- Memories are private by default and can be shared with specific agents in the same account.
- Shared memories are read-only for the agents they're shared with.
- Expiring shares: a share can end after a set number of days.

### Export and restore
- Signed export: download your memories as signed files, in parts that each fit in one request.
- Restore checks every signature, skips memories you already have, and marks files signed outside this server as "unverified origin".

### Agents and accounts
- Automatic memory for all agents: connecting agents are told to check Memoria at the start of a task and save what they learned once at the end.
- Developer sign-up with email verification, one API key per agent, and keys for new agents by email link.
- Public read-only demo keys to try Memoria.
- A local dashboard for looking after memories on your own computer.

### Paying
- Pay with $MEMORIA on Robinhood Chain: 1 credit = 2 actions, with free starter credits.
- Low-balance and out-of-actions emails to the account owner.
- An action is given back when it fails or is cancelled before it starts writing.

### Running Memoria
- A hosted server with a persistent data volume and a health check.
- Daily backups, including the agents' signing keys, kept private to their owner, plus a restore tool.
- Spam protection: request limits per address, agent and account, a request size limit, a wrong-key lockout, and real visitor addresses through the website.
- Runs comfortably in under 1 GB of memory.

### Security and reliability fixes
- Saves can no longer overwrite memories in other accounts, and shared readers can't edit what they read.
- Fixes from an independent review and later audits: server freezes, stuck memories, slow database calls holding up other requests, browser access to the server, duplicate or double-charged writes when a request is cancelled, text that can't be stored, and stricter export and restore checks.
- Repeat sign-ups using plus-address or Gmail dot variations of an existing email are refused.
