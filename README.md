# SealedBook

An autonomous DeFi agent that **cannot lie about what it did**.

Built for [ETHGlobal Agentic Markets](https://ethglobal.com/events/agenticmarkets) — Hedera *Smartest DeFi Agent* track.

---

**Live:** http://128.14.232.107/ · mirror: https://sealedbook.app.workbuddy.host/?sharecode=KLG32LBNCC

The page has no backend. Your browser talks to the Hedera JSON-RPC and Mirror
Node endpoints directly, so the numbers you see are the chain's answer, not
ours. A decision loop also runs on that host every three minutes and appends to
the same HCS topic — open the page twice an hour apart and the trail has grown.

---

## The problem

Every "AI trading agent" demo has the same three holes:

1. **The model holds the keys.** A prompt injection, a hallucinated amount, or one bad tool call and money moves.
2. **The guardrails live in the prompt.** "Never spend more than $50" is a sentence, not an enforcement mechanism. The model can be talked out of a sentence.
3. **The audit log lives in the same process.** If the process is compromised, the log is compromised. "Trust me, it checked" is not evidence.

SealedBook closes all three, and then publishes the receipts.

## What it does

```
live price (OKX / Gate.io / Coinbase / CoinGecko, cross-checked)
        │
        ▼
  redacted view          ← the model only ever sees this
  {price, vol band, inventory band, flow bias, last 5 outcomes}
        │
        ▼
  decision engine         → Intent(side, tier, reason_code, confidence)
        │                   no amount, no address, no key
        ▼
  deterministic guardrails (plain Python, 14 rules)
        │                   PASS / HOLD / REJECT
        ├── REJECT ────────────┐
        ▼                      │
  real swap on Hedera  ────────┤
  (constant-product pool)      │
        │                      │
        ▼                      ▼
  HCS audit topic  ←── every decision, including the refusals
```

### Claim 1 — the model never sees money

`planner.py` hands the model a `RedactedView`. It contains a *band* ("inventory LOW"), never a balance. It contains a *tier* (1/2/3), never a notional. The mapping `tier → dollars` lives in `orchestrator.py`, on the other side of the boundary.

Every audit record carries `view_sha256` — the SHA-256 of the exact string the model was shown. Anyone can recompute it against the published view and verify nothing extra was smuggled into the context.

### Claim 2 — the policy cannot be argued with

`guardrails.py` runs *after* the model finishes. It is 124 lines of plain Python with no LLM in the loop. It checks, in order: pair allow-list → notional validity → slippage → cooldown → daily budget → single-trade ceiling → rate limit → human-approval line.

The thresholds are never serialised into a prompt, so no jailbreak can discover them.

### Claim 3 — refusals are on-chain too

This is the part most demos skip. A record that only logs successes proves nothing about discipline. SealedBook writes **all three outcomes** to Hedera Consensus Service:

- `PASS` → with the fill price and quantity
- `HOLD` → parked for a human, nothing executes
- `REJECT` → with the rule code that killed it

Sequences 5 and 6 of our audit topic are the same agent, two cycles apart: one cleared, the next was refused by `COOLDOWN`. Both are immutable, both are timestamped by Hedera consensus, neither can be edited afterwards.

### Claim 4 — a second wall the agent cannot reach

The agent's rule engine says "no trade above $40". The pool contract says **no swap above $60, ever** — `maxSwapNotional` is `immutable`, set at deploy, with no setter.

If the signing key leaks, the attacker gets at most $60 per transaction against a $5,000 pool, and every one of those swaps emits a `Swap` event with the reason code the caller supplied. Two independent layers, and the outer one is not code that can be prompt-injected.

## Live on Hedera testnet

| Thing | ID | Link |
|---|---|---|
| Audit topic (HCS) | `0.0.11711246` | [hashscan](https://hashscan.io/testnet/topic/0.0.11711246) |
| Sandbox pool | `0.0.11711581` · `0xA22140d65c0bD2d871705f56721Fe4043EFEc13A` | [hashscan](https://hashscan.io/testnet/contract/0.0.11711581) |
| `HBARx` (base) | `0x09e84FEa7c2b14b2860F5F3c30540fB9C3DA8A61` | — |
| `sUSD` (quote) | `0x138c20af3692bCE12170a36B4a787Ba8B077d6E6` | — |
| First real swap | `0x2064f129d2b0…` | [hashscan](https://hashscan.io/testnet/transaction/0x2064f129d2b02163ff18b785f66521ac2787ce9720c2f894c2fba8ca9f806e5a) |

The pool was seeded at the **live HBAR/USD price** read from two independent venues at deploy time (`0.049887`). It is not a number we made up for the demo — the starting point of the curve was whatever the market said, so the slippage the agent pays afterwards is genuine.

## Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # hiero-sdk-python, web3, fastapi, httpx
cp .env.example .env                     # fill OPERATOR_ID / OPERATOR_KEY / HCS_TOPIC_ID

python smoke_hedera.py                   # create an audit topic, write one message
python check_guardrails.py               # 14 rules, four reproducible outcomes
python deploy_pool.py                    # deploy + seed the sandbox market
python -m sealedbook.orchestrator --cycles 3 --audit --amm
```

`--audit` writes to HCS. `--amm` settles passing intents as real swaps. Drop either flag and the system degrades gracefully: dry-run fills, local-only decisions.

## Repo layout

```
contracts/SealedBookPool.sol   ERC-20 + constant-product pool with an immutable cap
sealedbook/
  feeds.py          multi-venue price feed with a divergence gate
  planner.py        redacted view -> Intent (the only model-facing surface)
  guardrails.py     14 deterministic rules, no LLM
  contracts.py      Intent / Verdict data contracts
  orchestrator.py   one cycle end to end; owns the private tier->USD mapping
  audit.py          HCS append, with a Mirror Node verifier
  evm.py            compile, deploy, and swap against the pool
check_guardrails.py   the four-outcome self-test
deploy_pool.py        deploys and seeds at the live price
```

## What is real, and what is not

Being precise about this, because prizes get decided on it.

**Real:** the prices (up to four live venues, cross-checked), the swaps (settled on Hedera testnet, verifiable on HashScan), the audit trail (Hedera consensus timestamps, not local clocks), the guardrail logic, the contract cap.

**Not real:** the money. `HBARx` and `sUSD` are sandbox ERC-20s with an open `mint` — testnet only, never for mainnet. There is no liquidity provider earning fees, no arbitrage, no oracle manipulation defence beyond a multi-source divergence check. This is an execution and accountability layer, not a market-making business.

**Deliberately absent:** we do not claim the agent is profitable, and the Hedera track explicitly does not score that (*"we're judging how smart and useful your agent is, not how much it makes"*).

## Roadmap (post-hackathon)

- **ERC-8004 agent identity** — the agent gets an on-chain identity, so its track record is portable across venues.
- **Multi-agent competition** — two agents with different policies trading the same pool; the audit topic becomes a leaderboard that neither can fake.
- **x402 data payments** — the agent pays for its own order-flow signal, with the payment itself in the audit trail.
- **HCS-14 / threshold keys** — split the signing key so a single compromised process cannot move funds at all.

## License

MIT
