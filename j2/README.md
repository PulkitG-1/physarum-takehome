# J2: the AI's insecure tool vs my E6 tool

**The AI's tool:** (a) builds the URL from a model-supplied value; (b) uses a shared admin key from a committed `.env`; (c) stores the user's token in the task record; (d) logs request headers on failure.

- `insecure_tool.py`: that tool, one marked line per flaw. Never deploy it; it exists to be attacked.
- `test_j2_attacks.py`: each attack runs against it and against `../e6/billing_mcp.py`, behind one stub billing API. The secure side goes through the real MCP entry point with a real signed token.

| Attack | AI's tool | E6 tool |
|---|---|---|
| (a) `../admin/refunds`, `http://169.254.169.254/` | Request goes there, with the admin key | `invalid_invoice_id`, no request |
| (b) user A asks for B's invoice | Returns it | `invoice_not_found` |
| (b) POST | Reaches billing | Refused before sending |
| (c) search stores, logs, requests, result for the token | Found in the task record | Absent |
| (d) billing returns 500 | Logs hold `Bearer <token>` and the admin key | No token logged |

Mutation check: removing the id check, the customer header, the GET-only transport, or adding token logging to E6 each fails a test.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install -r ../e6/requirements.txt && .venv/bin/pytest -q
```
Result: 5 passed.
