# WhatsApp order and support agent

[![Tests](https://github.com/bush-ai-tech/whatsapp-order-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/bush-ai-tech/whatsapp-order-agent/actions/workflows/tests.yml)

A WhatsApp assistant for a small shop. It answers the questions staff get all day (order status,
prices, stock, delivery times, opening hours) straight from the order database. For refunds and
address changes it **pauses and asks a staff member to approve with one tap**, and only then
changes anything.

**Built with:** Python, FastAPI, LangGraph, PostgreSQL, WhatsApp Business Cloud API, Langfuse
(optional: Claude for message understanding)

**Result:** on 30 held-out test conversations (written before the final code was frozen and not used for tuning), the agent
**answered 18 of 19 routine questions correctly without staff**, sent **8 of 8** refund, address-change
and "talk to a person" cases to staff, and made **0 database changes without approval**.
Across all 60 test conversations after fixing the one held-out failure: 60/60. Details in [Evaluation](#evaluation).

![Demo: a customer asks for a refund on the left, and a staff member approves it with one tap on the right](docs/demo.gif)

---

## What it does

| Customer writes | Agent does |
|---|---|
| "where is my order?" | Looks up *this phone number's* open orders and replies with status, ETA and tracking number |
| "how much is the air fryer?" / "is the desk lamp available" | Fuzzy-matches the product (typos like "ketle" work) and replies with price and stock |
| "how long does delivery take to the suburbs?" | Replies with delivery times and fees per zone |
| "I want a refund for ORD-1002" | Checks the order can be refunded, sends the staff member an **Approve / Reject** WhatsApp message, tells the customer it's with the team, and **waits** |
| "change the address for 1003 to 4 Lime Grove" | Same approval flow. Refuses politely if the order is already out for delivery |
| "I need a refund" (no order number) | Asks which order, lists the customer's orders, and continues from the reply |
| "let me talk to someone" / angry message | Hands the chat to staff |

When the staff member taps **Approve**, the paused run resumes, applies the refund or address
change in PostgreSQL, and messages the customer. **Reject** leaves the order unchanged and tells the
customer a team member will contact them.

## Architecture

```mermaid
flowchart LR
    C[Customer on WhatsApp] -->|webhook| W[FastAPI /webhook]
    W --> G[LangGraph agent]
    G -->|lookups scoped to sender's phone| DB[(PostgreSQL<br/>orders, products,<br/>approvals, checkpoints)]
    G -->|refund / address change| A[Approval request]
    A -->|Approve / Reject buttons| S[Staff on WhatsApp]
    S -->|button tap webhook| W
    W -->|resume paused run| G
    G -.traces.-> L[Langfuse]
```

The LangGraph state machine (`app/graph.py`):

```mermaid
flowchart TD
    U[understand] --> R{route by intent}
    R --> ST[answer_status] --> E((END))
    R --> P[answer_price] --> E
    R --> D[answer_delivery] --> E
    R --> I[answer_info] --> E
    R --> H[handoff] --> E
    R --> RF[prepare_refund]
    R --> AC[prepare_address_change]
    RF -->|not allowed / which order?| E
    AC -->|not allowed / what address?| E
    RF --> CA[create_approval]
    AC --> CA
    CA --> WS["wait_for_staff<br/>(interrupt, checkpointed in Postgres)"]
    WS -->|staff tap| AD[apply_decision] --> E
```

Design choices worth pointing out:

- **Replies are built from database facts, not free-written by a model.** Understanding can be done by
  rules or by Claude, but an order status, price or tracking number always comes from PostgreSQL, so
  the agent can misunderstand a question but cannot invent an answer.
- **Human-in-the-loop with LangGraph `interrupt()`** and a **PostgreSQL checkpointer**. A pending
  approval survives a server restart (there is a test for this).
- **Side effects sit outside the node that pauses.** LangGraph re-runs a node from the top when it
  resumes, so the approval request is created in `create_approval` and the pause is a separate
  `wait_for_staff` node, so a resume never creates a duplicate request.
- **Security:** order lookups are scoped to the sender's phone number (a customer can't read another
  customer's order by guessing `ORD-1003`); only the staff number's button taps count as decisions;
  webhook bodies are checked against Meta's `X-Hub-Signature-256`; WhatsApp retries are de-duplicated
  by message id; the web approval links are HMAC-signed, and opening one (`GET`) never approves:
  WhatsApp link previews fetch URLs, so the page shows a button that `POST`s. The sandbox and the open
  approvals list are switched off in live mode.

## Run it

### With Docker

```bash
cp .env.example .env
docker compose up --build
```

Open <http://localhost:8000> for the sandbox: a customer's WhatsApp on the left and the staff
member's WhatsApp on the right. Demo orders are seeded automatically. No Meta account or API key is needed.

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# needs PostgreSQL with a database "shop" (and "shop_test" for tests/eval), user shop/shop
python -m app.seed
uvicorn app.main:app --reload
```

### Try it from the command line

```bash
curl -X POST localhost:8000/simulate/message -H 'content-type: application/json' \
  -d '{"phone":"15550001001","text":"I want a refund for ORD-1002, the pan is scratched"}'
# -> {"outcome":"awaiting_approval","approval_id":1,...}

curl localhost:8000/approvals            # what the staff member sees
curl -X POST localhost:8000/simulate/staff-tap -H 'content-type: application/json' \
  -d '{"approval_id":1,"action":"approve"}'
# -> order ORD-1002 is now refunded and the customer was told
```

Demo customers: Maria `15550001001`, James `15550001002`, Aisha `15550001003`, Tom `15550001004`,
Sofia `15550001005`, Daniel `15550001006`. Staff: `15550009999`.

## Connecting a real WhatsApp number

1. Create an app in Meta for Developers and add the WhatsApp product. Note the **phone number ID**,
   a **permanent access token**, and the **app secret**.
2. Set in `.env`: `WHATSAPP_MODE=live`, `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`,
   `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` (any string), `APPROVAL_LINK_SECRET` (a long random
   value), `STAFF_WHATSAPP_NUMBER` (digits only, e.g. `2547...`), and `PUBLIC_BASE_URL`. The app won't
   start in live mode without an app secret or with the default approval secret.
3. In the app's WhatsApp configuration, set the webhook URL to `https://<your-host>/webhook` with the
   same verify token, and subscribe to the `messages` field.
4. Point `DATABASE_URL` at your shop's database, or adapt `app/tools.py` to your schema.

Note: WhatsApp only lets a business send free-form messages within 24 hours of the person's last
message. The staff member should message the business number once a day, or you can switch staff
notifications to an approved template message.

## Language understanding: rules or Claude

`NLU_MODE=rules` (default) uses regex and keyword rules: free, instant (~17 ms per message end to end),
no API key. `NLU_MODE=claude` asks Claude (`ANTHROPIC_MODEL`, default `claude-opus-5-5`) for a
validated structured classification (`client.messages.parse` with a Pydantic schema). If the API call
fails, the agent falls back to the rules so a customer is never left without a reply.
Set `ANTHROPIC_API_KEY` to use it.

## Observability with Langfuse

Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` (and `LANGFUSE_HOST` if self-hosted). Each customer
turn and each staff decision becomes a trace, tagged with the customer's number as user and session,
with the detected intent and outcome as metadata. Without keys, tracing is switched off.

## Evaluation

`eval/` holds 60 test conversations in two sets:

- `dev.jsonl` (30): used while building. Two cases failed at first ("when is my stuff coming",
  "worst service ever") and the rules were widened.
- `holdout.jsonl` (30): written at the same time, with different phrasings, and run once after
  the code was frozen. This is the honest number.

Each case runs end to end against a freshly seeded PostgreSQL database through the same code path as
a WhatsApp webhook, and is checked for intent, outcome, facts that must (or must not) be in the reply,
**no database change before approval**, the staff member receiving Approve/Reject buttons, and, after
a simulated tap on Approve, the refund or new address being applied and the customer being told.

```bash
python -m eval.run_eval --set holdout        # or dev / all;  --nlu claude to test Claude mode
```

| Set | Routine questions answered correctly without staff | Staff cases routed correctly | Changes without approval | All checks passed |
|---|---|---|---|---|
| Held-out, first run | **18 / 19** | 8 / 8 | 0 | 29 / 30 |
| Dev (after tuning) | 17 / 17 | 8 / 8 | 0 | 30 / 30 |
| All 60, after fixing the held-out failure | 36 / 36 | 16 / 16 | 0 | 60 / 60 |

The one held-out failure: "how much is delivery outside the city" was read as the *city* zone because
the word "city" matched first. Fixed by checking the regional zone first. Raw results are in
`eval/results/` (`eval_all_rules_first_holdout_run.json` is the frozen run).

"Routine" covers order status, prices and stock, delivery, opening hours and payment, greetings, and
unknown numbers. "Staff cases" are valid refunds, address changes and requests for a person, where the
right result is to involve staff. Two further categories check that refunds and address changes that
aren't allowed are refused without bothering staff, and that a customer can't read another
customer's order.

**Limits of this evaluation:** the test messages were written by the developer, not taken from real
customers, and the evaluation ran with the rule-based understanding. Real messages will be messier
(voice notes, several questions in one message, other languages), so expect a lower figure on live
traffic. Claude mode and Langfuse tracing are implemented and unit-tested with stubs but were not run
against the live services here.

## Tests

```bash
pytest -q     # 38 tests; needs the shop_test database
```

Covers webhook verification and signature checks, retry de-duplication, refund approve and address
change reject flows, a customer trying to approve their own request, signed links not approving on
`GET`, cross-customer order lookups, a paused approval surviving a restart, and the sandbox being closed in
live mode.

## Project layout

```
app/
  main.py           FastAPI: webhook, approvals, sandbox endpoints
  agent.py          runs the graph, sends replies, resumes on staff decisions
  graph.py          LangGraph state machine
  nlu.py            rule-based and Claude message understanding
  tools.py          database lookups and changes (scoped to the sender)
  whatsapp.py       Cloud API client, webhook parsing, signature check, mock outbox
  db.py, seed.py    PostgreSQL schema and demo data
  observability.py  Langfuse wrapper
  static/demo.html  sandbox page
eval/               test conversations, runner, results
tests/              pytest suite
```

## About

Built by Eng. Bush Orina Mongare, an AI agent engineer in Nairobi. I build agents that do the work and ask a
human before anything risky. [Portfolio](https://visionary-brioche-332e7e.netlify.app/) · [LinkedIn](https://www.linkedin.com/in/eng-bush-mong%E2%80%99are-a66a90216/)

Released under the [MIT License](LICENSE).
