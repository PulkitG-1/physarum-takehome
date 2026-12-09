# E6: a read-only `get_invoice` tool through MCP

**Idea:** a separate billing-MCP service. It takes the user from the verified token, and calls billing with its own read-only credential. The model only ever passes an invoice id.

## What `billing_mcp.py` enforces
- **Caller:** user access tokens only (the right `client_id`, an `invoices.read` scope, a `customer_id` claim). M2M tokens, ID tokens and other issuers are rejected.
- **Input:** `invoice_id` must fully match `^inv_[A-Za-z0-9]{8,32}$`, so `../refunds` never reaches a URL.
- **Ownership:** another customer's invoice and a missing one return the same `invoice_not_found`, so ids can't be probed. The owner is re-checked after the fetch.
- **Read-only:** the HTTP transport refuses anything but GET or HEAD before sending.
- **Limits:**
  - 8 s total budget; at most 2 retries, only on timeouts and 502–504;
  - reading stops at 64 KiB;
  - field allowlist, at most 20 line items, markup stripped.
- **Logs:** the validated id, `sub`, the outcome and the latency. Never the raw input.
- **Serving:** `0.0.0.0:8080`, stateless (any replica can serve any call), `GET /health`, matching agentic-platform's `mcp-server` Helm chart. Refuses to start without its public key and service token.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pytest -q
```
20 tests against a stub billing API (`httpx.MockTransport`), including one over real streamable HTTP with no session id. `mcp==1.26.0` is the version agentic-platform locks. Mutation check: 13 deliberate bugs, and each one fails a test.

**Simplified:** the token-signing public key comes from an environment variable, not Cognito's key-set URL.
