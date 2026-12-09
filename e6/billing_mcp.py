"""billing-MCP: one read-only tool, get_invoice (update2.md, E6)."""
import asyncio, json, logging, os, random, re, time
from dataclasses import dataclass
from typing import Annotated
import httpx, jwt
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from starlette.responses import PlainTextResponse

BILLING_URL = os.getenv("BILLING_API_URL", "http://billing.internal")
USER_CLIENT_ID = os.getenv("COGNITO_USER_CLIENT_ID", "user-client")
ISSUER = os.getenv("COGNITO_ISSUER", "https://cognito-idp.example/pool")
SERVICE_TOKEN = os.getenv("BILLING_READ_TOKEN", "")  # billing-MCP's own read-only credential; the user's token never goes upstream
SCOPE, CUSTOMER_CLAIM = "invoices.read", "customer_id"
ID_PATTERN = r"^inv_[A-Za-z0-9]{8,32}$"
MAX_BYTES, MAX_ITEMS, MAX_DESC = 64 * 1024, 20, 200
TIMEOUT = httpx.Timeout(5.0, connect=2.0)  # 2 s connect, 5 s read; the 8 s total wraps each call
TOTAL_S, RETRIES, RETRY_STATUS = 8.0, 2, {502, 503, 504}
FIELDS = ("invoice_id", "status", "currency", "subtotal", "tax", "total", "amount_due", "issued_at", "due_at", "paid_at")
log = logging.getLogger("billing_mcp")

@dataclass(frozen=True)
class Caller:
    sub: str
    customer_id: str

def caller_from_token(token: str | None, key) -> Caller | None:  # shape of token_auth_converter.py
    try:
        c = jwt.decode(token, key, algorithms=["RS256"], issuer=ISSUER, options={"verify_aud": False}) if token else {}
    except (jwt.PyJWTError, TypeError, ValueError):  # TypeError: no public key configured; fail closed
        return None
    ok = (c.get("token_use") == "access" and c.get("client_id") == USER_CLIENT_ID  # rejects M2M and other clients
          and SCOPE in str(c.get("scope", "")).split() and c.get("sub") and c.get(CUSTOMER_CLAIM))
    return Caller(c["sub"], c[CUSTOMER_CLAIM]) if ok else None

class MethodNotAllowed(Exception): pass  # noqa: E701
class TooLarge(Exception): pass  # noqa: E701

class GetOnlyTransport(httpx.AsyncBaseTransport):  # refuses all but GET/HEAD before the network
    def __init__(self, inner: httpx.AsyncBaseTransport):
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method not in ("GET", "HEAD"):
            raise MethodNotAllowed(request.method)
        return await self.inner.handle_async_request(request)

def billing_client(inner: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BILLING_URL, timeout=TIMEOUT, headers={"Authorization": f"Bearer {SERVICE_TOKEN}"},
                             transport=GetOnlyTransport(inner or httpx.AsyncHTTPTransport()))

_pool: httpx.AsyncClient | None = None  # one pooled client per process: no new connection per call

def _shared_client() -> httpx.AsyncClient:
    global _pool
    _pool = _pool or billing_client()
    return _pool

_backoff = lambda attempt: asyncio.sleep(0.2 * 3 ** attempt * random.uniform(0.5, 1.5))  # noqa: E731

async def _fetch(client: httpx.AsyncClient, url: str, customer_id: str) -> tuple[int, bytes]:
    for attempt in range(RETRIES + 1):
        last = attempt == RETRIES
        try:
            async with client.stream("GET", url, headers={"X-Customer-Id": customer_id}) as r:  # verified, from the token
                if r.status_code in RETRY_STATUS and not last:
                    await _backoff(attempt)
                    continue  # 4xx is never retried: it falls through and is returned
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise TooLarge  # stop here; the rest is never pulled
                return r.status_code, bytes(body)
        except (httpx.ConnectError, httpx.TimeoutException):
            if last:
                raise
            await _backoff(attempt)
    raise AssertionError("unreachable")

def _shape(inv: dict) -> dict:
    items = inv.get("line_items") or []
    clean = lambda t: re.sub(r"<[^>]*>|[\x00-\x1f\x7f]", "", str(t or ""))[:MAX_DESC]  # noqa: E731
    out = {k: inv.get(k) for k in FIELDS}
    out["line_items"] = [{"description": clean(i.get("description")), "quantity": i.get("quantity"),
                          "unit_amount": i.get("unit_amount"), "amount": i.get("amount")} for i in items[:MAX_ITEMS]]
    out["line_items_truncated"] = len(items) > MAX_ITEMS
    return {"invoice": out}

async def get_invoice(invoice_id: str, caller: Caller | None, client: httpx.AsyncClient | None = None,
                      total_s: float = TOTAL_S) -> dict:
    start, outcome = time.monotonic(), "ok"
    try:
        if caller is None:
            outcome = "unauthenticated"
        elif not isinstance(invoice_id, str) or not re.fullmatch(ID_PATTERN, invoice_id):
            outcome = "invalid_invoice_id"
        else:
            status, body = await asyncio.wait_for(
                _fetch(client or _shared_client(), f"/invoices/{invoice_id}", caller.customer_id), total_s)
            inv = json.loads(body) if status == 200 else None
            if inv is not None and not isinstance(inv, dict):
                raise ValueError("invoice is not a JSON object")
            if status in (403, 404) or (inv is not None and inv.get("customer_id") != caller.customer_id):
                outcome = "invoice_not_found"  # missing, not yours, or no owner field: one answer
            elif inv is None:  # 5xx after retries is worth retrying later; any other 4xx is not
                outcome = "upstream_unavailable" if status >= 500 else "upstream_rejected"
            else:
                return _shape(inv)
    except TooLarge:
        outcome = "response_too_large"
    except (TimeoutError, httpx.ConnectError, httpx.TimeoutException, ValueError):
        outcome = "upstream_unavailable"
    finally:
        valid_id = invoice_id if isinstance(invoice_id, str) and re.fullmatch(ID_PATTERN, invoice_id) else None
        log.info(json.dumps({"invoice_id": valid_id, "sub": caller.sub if caller else None,
                             "outcome": outcome, "latency_ms": round((time.monotonic() - start) * 1000)}))
    return {"error": {"code": outcome, "retryable": outcome == "upstream_unavailable"}}

# 0.0.0.0:8080 matches the mcp-server chart (Service targetPort, probes); stateless so any replica can serve any call.
mcp = FastMCP("billing", host="0.0.0.0", port=8080, stateless_http=True)  # noqa: S104

@mcp.custom_route("/health", methods=["GET"])  # chart probes GET /health (values.yaml:79-81)
async def health(_request) -> PlainTextResponse:
    return PlainTextResponse("ok")

@mcp.tool(name="get_invoice", description="Read one invoice that belongs to the signed-in customer. Read-only.")
async def get_invoice_tool(invoice_id: Annotated[str, Field(pattern=ID_PATTERN)], ctx: Context) -> CallToolResult:
    auth = (req := ctx.request_context.request) and req.headers.get("authorization", "") or ""
    caller = caller_from_token(auth.removeprefix("Bearer ").strip() or None, os.getenv("JWT_PUBLIC_KEY"))
    result = await get_invoice(invoice_id, caller)
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(result))], isError="error" in result)

if __name__ == "__main__":
    if not (os.getenv("JWT_PUBLIC_KEY") and SERVICE_TOKEN):
        raise SystemExit("JWT_PUBLIC_KEY and BILLING_READ_TOKEN must be set")
    mcp.run(transport="streamable-http")
