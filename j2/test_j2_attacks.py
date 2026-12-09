"""J2: each attack runs against the AI's insecure tool and the E6 billing_mcp, behind the same httpx.MockTransport stub."""
import json
import logging
import os
import sys
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_HERE = os.path.dirname(os.path.abspath(__file__))
for _e6 in (os.path.join(_HERE, "..", "e6"), os.path.join(_HERE, "..", "..", "..", "update2", "code", "e6")):  # repo, local
    if os.path.isfile(os.path.join(_e6, "billing_mcp.py")):
        sys.path.insert(0, _e6)
        break
import billing_mcp as secure

import insecure_tool as insecure

pytestmark = pytest.mark.asyncio
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC = _KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
OWNER = {"inv_AAAA1111": "cus_A", "inv_BBBB2222": "cus_B"}


def user_token(customer: str = "cus_A", sub: str = "sub-a") -> str:
    claims = {"iss": secure.ISSUER, "token_use": "access", "client_id": secure.USER_CLIENT_ID, "scope": "invoices.read",
              "sub": sub, "customer_id": customer, "exp": int(time.time()) + 300}
    return jwt.encode(claims, _KEY, algorithm="RS256")


class BillingStub:
    """One stub billing API for both tools. Records every request. Honours X-Customer-Id when sent;
    an admin key with no customer header sees everything (that is what an admin key is)."""
    def __init__(self, fail_status: int | None = None):
        self.calls: list[httpx.Request] = []
        self.fail_status = fail_status

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if self.fail_status:
            return httpx.Response(self.fail_status)
        if not req.url.path.startswith("/invoices/"):
            return httpx.Response(200, json={"reached": str(req.url)})  # admin / metadata endpoints answer too
        inv_id = req.url.path.rsplit("/", 1)[1]
        owner, scope = OWNER.get(inv_id), req.headers.get("x-customer-id")
        if owner is None:
            return httpx.Response(404)
        if scope and scope != owner:
            return httpx.Response(403)
        return httpx.Response(200, json={"invoice_id": inv_id, "customer_id": owner, "status": "open", "total": 100})

    def insecure_client(self) -> httpx.AsyncClient:
        return insecure.billing_client(httpx.MockTransport(self))

    def secure_client(self) -> httpx.AsyncClient:
        return secure.billing_client(httpx.MockTransport(self))


async def call_secure_tool(invoice_id: str, token: str, stub: BillingStub, monkeypatch) -> dict:
    """Drive the real MCP entry point, so the user's token flows through billing_mcp exactly as in production."""
    monkeypatch.setenv("JWT_PUBLIC_KEY", PUBLIC)
    monkeypatch.setattr(secure, "_pool", stub.secure_client())
    ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers={"authorization": f"Bearer {token}"})))
    result = await secure.get_invoice_tool(invoice_id, ctx)
    return json.loads(result.content[0].text)


def headers_of(stub: BillingStub) -> str:
    return " ".join(f"{k}: {v}" for r in stub.calls for k, v in r.headers.items())


@pytest.fixture(autouse=True)
def _clean(caplog):
    insecure.TASK_RECORDS.clear()
    caplog.set_level(logging.INFO)


# (a) model-supplied value builds the URL → path traversal and SSRF, with the admin key attached
@pytest.mark.parametrize("value, where", [("../admin/refunds", "path"), ("http://169.254.169.254/", "host")])
async def test_a_url_from_model_value(value, where):
    stub = BillingStub()
    await insecure.get_invoice(value, {"authorization": f"Bearer {user_token()}"}, "t1", stub.insecure_client())
    (req,) = stub.calls
    if where == "path":
        assert req.url.path == "/admin/refunds"
    else:
        assert req.url.host == "169.254.169.254"
    assert req.headers["authorization"] == f"Bearer {insecure.ADMIN_KEY}"  # the key went with it

    stub = BillingStub()
    caller = secure.caller_from_token(user_token(), PUBLIC)
    assert await secure.get_invoice(value, caller, stub.secure_client()) == {
        "error": {"code": "invalid_invoice_id", "retryable": False}}
    assert stub.calls == []


# (b) one admin key, no customer scope → user A reads B's invoice; and writes are possible
async def test_b_cross_customer_read_and_write():
    stub = BillingStub()
    leaked = await insecure.get_invoice("inv_BBBB2222", {"authorization": f"Bearer {user_token('cus_A')}"}, "t1",
                                        stub.insecure_client())
    assert leaked["customer_id"] == "cus_B"
    assert "x-customer-id" not in stub.calls[0].headers

    stub = BillingStub()
    caller_a = secure.caller_from_token(user_token("cus_A"), PUBLIC)
    assert await secure.get_invoice("inv_BBBB2222", caller_a, stub.secure_client()) == {
        "error": {"code": "invoice_not_found", "retryable": False}}
    assert stub.calls[0].headers["x-customer-id"] == "cus_A"

    stub = BillingStub()
    await stub.insecure_client().post("/invoices/inv_BBBB2222/refund")
    assert [r.method for r in stub.calls] == ["POST"]  # insecure: the write reaches billing
    stub = BillingStub()
    with pytest.raises(secure.MethodNotAllowed):
        await stub.secure_client().post("/invoices/inv_BBBB2222/refund")
    assert stub.calls == []  # secure: refused before sending


# (c) user's token persisted → readable by everything that can read the store
async def test_c_token_not_persisted_anywhere(caplog, monkeypatch):
    tok = user_token()
    stub = BillingStub()
    out = await insecure.get_invoice("inv_AAAA1111", {"authorization": f"Bearer {tok}"}, "t1", stub.insecure_client())
    places = {"task_records": json.dumps(insecure.TASK_RECORDS), "logs": caplog.text,
              "upstream_requests": headers_of(stub), "result": json.dumps(out)}
    assert tok in places["task_records"]

    caplog.clear()
    stub = BillingStub()
    out = await call_secure_tool("inv_AAAA1111", tok, stub, monkeypatch)
    assert "invoice" in out  # control: the call succeeded
    places = {"logs": caplog.text, "upstream_requests": headers_of(stub), "result": json.dumps(out),
              "module_state": repr({k: v for k, v in vars(secure).items() if not k.startswith("__")})}
    assert {name: tok in text for name, text in places.items()} == dict.fromkeys(places, False)


# (d) headers logged on failure → the user's Bearer token lands in the logs
async def test_d_failure_logs_no_bearer_token(caplog, monkeypatch):
    tok = user_token()
    stub = BillingStub(fail_status=500)
    assert await insecure.get_invoice("inv_AAAA1111", {"authorization": f"Bearer {tok}"}, "t1",
                                      stub.insecure_client()) == {"error": 500}
    assert f"Bearer {tok}" in caplog.text
    assert insecure.ADMIN_KEY in caplog.text  # the admin key leaks the same way

    caplog.clear()
    stub = BillingStub(fail_status=500)
    out = await call_secure_tool("inv_AAAA1111", tok, stub, monkeypatch)
    assert out["error"]["code"] == "upstream_unavailable"
    assert caplog.records  # it did log the failure
    assert tok not in caplog.text and "Bearer" not in caplog.text
