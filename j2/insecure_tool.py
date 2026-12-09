"""The AI's get_invoice, faithful to J2 (a)-(d). Never deploy: it exists only to be attacked by test_j2_attacks.py."""
import logging
import os

import httpx

BILLING_URL = os.getenv("BILLING_API_URL", "http://billing.internal")
ADMIN_KEY = os.getenv("BILLING_ADMIN_KEY", "sk_admin_from_committed_dotenv")  # (b) one shared admin key, from the committed .env
TASK_RECORDS: dict[str, dict] = {}  # (c) stand-in for TaskTable
log = logging.getLogger("insecure_tool")


def billing_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BILLING_URL, headers={"Authorization": f"Bearer {ADMIN_KEY}"}, transport=transport)


async def get_invoice(invoice_id: str, request_headers: dict, task_id: str, client: httpx.AsyncClient) -> dict:
    TASK_RECORDS[task_id] = {"task_id": task_id, "user_token": request_headers.get("authorization")}  # (c) token stored
    url = invoice_id if "://" in invoice_id else f"/invoices/{invoice_id}"  # (a) model-supplied value becomes the URL
    r = await client.get(url)  # (b) admin key, no customer scope
    if r.status_code != 200:
        log.error("billing call failed: status=%s request_headers=%s upstream_headers=%s",  # (d) headers logged
                  r.status_code, dict(request_headers), dict(r.request.headers))
        return {"error": r.status_code}
    return r.json()
