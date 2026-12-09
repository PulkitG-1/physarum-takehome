"""Tests for billing_mcp. The billing API is an httpx.MockTransport stub; nothing touches the network."""
import asyncio, json, logging, time

import httpx, jwt, pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import billing_mcp as b

pytestmark = pytest.mark.asyncio
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC = _KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def token(**over) -> str:
    claims = {"iss": b.ISSUER, "token_use": "access", "client_id": b.USER_CLIENT_ID, "scope": "openid invoices.read",
              "sub": "sub-a", "customer_id": "cus_A", "exp": int(time.time()) + 300, **over}
    return jwt.encode(claims, _KEY, algorithm="RS256")


def invoice(customer: str, n_items: int = 1) -> dict:
    return {"invoice_id": "inv_AAAA1111", "customer_id": customer, "status": "open", "currency": "USD", "total": 100,
            "amount_due": 100, "billing_address": "1 Secret St", "email": "a@example.com", "pdf_url": "https://signed",
            "line_items": [{"description": f"<b>Item {i}</b> SECRETLINE", "quantity": 1, "unit_amount": 100,
                            "amount": 100, "internal_note": "x"} for i in range(n_items)]}


class Stub:
    """Billing API stub: records every request it receives."""
    def __init__(self, handler):
        self.calls: list[httpx.Request] = []
        self.handler = handler

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return await self.handler(request)

    def client(self) -> httpx.AsyncClient:
        return b.billing_client(httpx.MockTransport(self))


def caller(**over) -> b.Caller | None:
    return b.caller_from_token(token(**over), PUBLIC)


async def test_another_customers_invoice_is_not_found_like_a_missing_one(caplog):
    caplog.set_level(logging.INFO, logger="billing_mcp")
    by_id = {"inv_BBBB2222": httpx.Response(403), "inv_MISS0000": httpx.Response(404),
             "inv_LEAK3333": httpx.Response(200, json=invoice("cus_B")),  # billing API wrongly returns B's invoice
             "inv_AAAA1111": httpx.Response(200, json=invoice("cus_A", n_items=25))}

    async def handler(req):
        return by_id[req.url.path.rsplit("/", 1)[1]]
    stub, a = Stub(handler), caller()

    other, missing, leaked = [await b.get_invoice(i, a, stub.client()) for i in ("inv_BBBB2222", "inv_MISS0000", "inv_LEAK3333")]
    own = await b.get_invoice("inv_AAAA1111", a, stub.client())

    assert json.dumps(other) == json.dumps(missing) == json.dumps(leaked)
    assert other == {"error": {"code": "invoice_not_found", "retryable": False}}
    assert "SECRETLINE" not in caplog.text and "cus_B" not in caplog.text
    # no token passthrough: billing sees our service credential plus the verified customer, never the user's JWT
    assert all(r.headers["authorization"] == f"Bearer {b.SERVICE_TOKEN}" and r.headers["x-customer-id"] == "cus_A"
               for r in stub.calls)
    assert not any(token() .split(".")[0] in r.headers["authorization"] for r in stub.calls)
    inv = own["invoice"]  # control: the owner gets the allowlisted shape
    assert len(inv["line_items"]) == 20 and inv["line_items_truncated"] is True
    assert inv["line_items"][0] == {"description": "Item 0 SECRETLINE", "quantity": 1, "unit_amount": 100, "amount": 100}
    assert not {"customer_id", "billing_address", "email", "pdf_url"} & inv.keys()


async def test_missing_token_never_reaches_billing():
    stub = Stub(lambda req: pytest.fail("billing API was called"))
    assert b.caller_from_token(None, PUBLIC) is None
    assert await b.get_invoice("inv_AAAA1111", None, stub.client()) == {"error": {"code": "unauthenticated", "retryable": False}}
    assert stub.calls == []


@pytest.mark.parametrize("bad", ["../refunds", "inv_AAAA1111/../x", "inv_AAAA1111\n", "inv_short", None])
async def test_bad_invoice_id_never_reaches_billing(bad):
    stub = Stub(lambda req: pytest.fail("billing API was called"))
    caller = b.caller_from_token(token(), PUBLIC)
    assert await b.get_invoice(bad, caller, stub.client()) == {"error": {"code": "invalid_invoice_id", "retryable": False}}


@pytest.mark.parametrize("over", [
    {"client_id": "m2m-client", "sub": "m2m-client"},   # M2M client-credentials token
    {"client_id": "some-other-client"},                 # another app in the pool
    {"token_use": "id"},                                # ID token, not access
    {"scope": "openid"},                                # missing invoices.read
    {"customer_id": None},                              # no customer claim
    {"iss": "https://evil.example"},                    # wrong issuer
])
async def test_wrong_caller_is_rejected(over):
    assert caller(**over) is None


async def test_write_attempt_raises_before_any_request():
    stub = Stub(lambda req: pytest.fail("request reached the transport"))
    async with stub.client() as client:
        with pytest.raises(b.MethodNotAllowed):
            await client.post("/invoices/inv_AAAA1111", json={"status": "void"})
    assert stub.calls == []


async def test_oversized_response_stops_reading_at_64_kib():
    pulled = 0

    async def body():
        nonlocal pulled
        for _ in range(1024):  # 1 MiB in 1 KiB chunks
            pulled += 1
            yield b"x" * 1024

    async def handler(req):
        return httpx.Response(200, content=body())
    result = await b.get_invoice("inv_AAAA1111", caller(), Stub(handler).client())
    assert result == {"error": {"code": "response_too_large", "retryable": False}}
    assert pulled <= 66


async def test_slow_upstream_returns_retryable_error_within_budget():
    async def handler(req):
        await asyncio.sleep(30)
        return httpx.Response(200, json=invoice("cus_A"))
    stub, started = Stub(handler), time.monotonic()
    result = await b.get_invoice("inv_AAAA1111", caller(), stub.client(), total_s=0.5)
    assert result == {"error": {"code": "upstream_unavailable", "retryable": True}}
    assert time.monotonic() - started < 2 and len(stub.calls) <= 3

    async def read_timeout(req):  # what httpx raises when the 5 s read timeout fires
        raise httpx.ReadTimeout("slow", request=req)
    stub = Stub(read_timeout)
    result = await b.get_invoice("inv_AAAA1111", caller(), stub.client())
    assert result == {"error": {"code": "upstream_unavailable", "retryable": True}}
    assert len(stub.calls) == 3  # first try + 2 retries, then stop


async def test_retries_only_on_502_to_504_never_on_4xx(caplog, monkeypatch):
    monkeypatch.setattr(b, "_backoff", lambda attempt: asyncio.sleep(0))
    codes = iter([503, 502, 200])

    async def flaky(req):
        code = next(codes)
        return httpx.Response(code, json=invoice("cus_A")) if code == 200 else httpx.Response(code)
    stub = Stub(flaky)
    assert "invoice" in await b.get_invoice("inv_AAAA1111", caller(), stub.client())
    assert len(stub.calls) == 3  # two retries, then success

    stub = Stub(lambda req: asyncio.sleep(0, httpx.Response(400)))
    result = await b.get_invoice("inv_AAAA1111", caller(), stub.client())
    assert len(stub.calls) == 1 and result["error"]["retryable"] is False  # a 4xx is never retried

    caplog.set_level(logging.INFO, logger="billing_mcp")  # raw model input never reaches the logs
    await b.get_invoice("inv_x\n{\"outcome\": \"ok\"}", caller(), Stub(lambda r: pytest.fail("called")).client())
    assert '"invoice_id": null' in caplog.text and "inv_x" not in caplog.text


async def test_model_sees_only_get_invoice_with_the_id_pattern():
    tools = await b.mcp.list_tools()
    assert [t.name for t in tools] == ["get_invoice"]
    assert tools[0].inputSchema["properties"]["invoice_id"]["pattern"] == b.ID_PATTERN
    assert set(tools[0].inputSchema["required"]) == {"invoice_id"}  # no customer or user field for the model to fill


async def _post_tool(client: httpx.AsyncClient, auth: str | None) -> dict:
    """One tools/call with no initialize and no mcp-session-id, as a request landing on a fresh replica would."""
    headers = {"accept": "application/json, text/event-stream", **({"authorization": auth} if auth else {})}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_invoice", "arguments": {"invoice_id": "inv_AAAA1111"}}}
    r = await client.post("/mcp", headers=headers, json=body)
    assert r.status_code == 200, r.text
    data = next(line.removeprefix("data: ") for line in r.text.splitlines() if line.startswith("data: "))
    return json.loads(data)["result"]


async def test_served_on_8080_stateless_with_health(monkeypatch):
    assert (b.mcp.settings.host, b.mcp.settings.port, b.mcp.settings.stateless_http) == ("0.0.0.0", 8080, True)
    monkeypatch.setenv("JWT_PUBLIC_KEY", PUBLIC.decode())
    stub = Stub(lambda req: asyncio.sleep(0, httpx.Response(200, json=invoice("cus_A"))))
    monkeypatch.setattr(b, "_pool", stub.client())
    app = b.mcp.streamable_http_app()
    async with b.mcp.session_manager.run(), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://billing-mcp") as client:
        assert (await client.get("/health")).text == "ok"
        own = await _post_tool(client, f"Bearer {token()}")  # the user's token reaches the tool through HTTP
        anon = await _post_tool(client, None)
    assert own["isError"] is False and json.loads(own["content"][0]["text"])["invoice"]["invoice_id"] == "inv_AAAA1111"
    assert anon["isError"] is True and json.loads(anon["content"][0]["text"])["error"]["code"] == "unauthenticated"
    assert len(stub.calls) == 1  # the anonymous call never reached billing


async def test_unset_public_key_fails_closed():
    assert b.caller_from_token(token(), None) is None  # PyJWT raises TypeError here, not PyJWTError
