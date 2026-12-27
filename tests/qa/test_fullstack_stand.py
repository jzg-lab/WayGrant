from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest

asyncpg = pytest.importorskip(
    "asyncpg",
    reason="full-stack QA database checks require asyncpg",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_URL = os.getenv("QA_FRONTEND_URL", "http://127.0.0.1:18082").rstrip("/")
API_BASE_URL = os.getenv("QA_API_BASE_URL", FRONTEND_URL).rstrip("/")
WEBHOOK_BASE_URL = os.getenv(
    "QA_WEBHOOK_BASE_URL",
    os.getenv("QA_BASE_URL", "http://127.0.0.1:18080"),
).rstrip("/")
REMNAWAVE_HEALTH_URL = os.getenv(
    "QA_REMNAWAVE_HEALTH_URL",
    "http://127.0.0.1:3001/health",
)
DB_DSN = os.getenv(
    "QA_DB_DSN",
    "postgresql://remnawave_minishop:remnawave_minishop@127.0.0.1:6768/remnawave_minishop",
)


@dataclass(frozen=True)
class WebAuthSession:
    user_id: int
    csrf_token: str
    cookie_header: str

    def headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Cookie": self.cookie_header,
            "X-CSRF-Token": self.csrf_token,
        }


@pytest.fixture(scope="session")
def client() -> Iterator[httpx.Client]:
    with httpx.Client(
        base_url=API_BASE_URL,
        timeout=httpx.Timeout(25.0, connect=5.0),
        follow_redirects=False,
    ) as http_client:
        _wait_for_http(http_client, "/api/bootstrap")
        yield http_client


def _wait_for_http(client: httpx.Client, path: str, *, timeout_seconds: int = 90) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            response = client.get(path)
            if response.status_code == 200:
                return
            last_error = AssertionError(response.text)
        except (httpx.HTTPError, OSError) as exc:
            last_error = exc
        time.sleep(1)
    raise AssertionError(f"{path} did not become ready: {last_error}")


def _ok(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code < 400, response.text
    data: dict[str, Any] = response.json()
    assert data.get("ok") is True, data
    return data


def _cookie_header_from(response: httpx.Response) -> str:
    cookie = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookie.load(header)
    values = {
        name: morsel.value
        for name, morsel in cookie.items()
        if name in {"rw_webapp_session", "rw_webapp_csrf"}
    }
    assert "rw_webapp_session" in values, response.headers
    assert "rw_webapp_csrf" in values, response.headers
    return "; ".join(f"{name}={value}" for name, value in values.items())


def login_email(client: httpx.Client, email: str) -> WebAuthSession:
    request_data = _ok(
        client.post(
            "/api/auth/email/request",
            json={"email": email, "language": "en"},
        )
    )
    code = str(request_data.get("email_code") or request_data.get("code") or "").strip()
    assert code and len(code) == 6, request_data

    verify_response = client.post(
        "/api/auth/email/verify",
        json={"email": email, "code": code},
    )
    verify_data = _ok(verify_response)
    csrf_token = str(verify_data.get("csrf_token") or "").strip()
    assert csrf_token, verify_data
    return WebAuthSession(
        user_id=int(verify_data["user_id"]),
        csrf_token=csrf_token,
        cookie_header=_cookie_header_from(verify_response),
    )


async def _assert_no_entitlements(user_id: int) -> None:
    connection = await asyncpg.connect(DB_DSN)
    try:
        assert await connection.fetchval(
            """
            SELECT panel_user_uuid IS NULL
               AND NOT EXISTS (SELECT FROM subscriptions WHERE user_id = $1)
               AND NOT EXISTS (SELECT FROM payments WHERE user_id = $1)
               AND NOT EXISTS (SELECT FROM subscription_gifts WHERE purchaser_id = $1)
               AND NOT EXISTS (SELECT FROM user_services WHERE user_id = $1)
            FROM users WHERE user_id = $1
            """,
            user_id,
        )
    finally:
        await connection.close()


def _find_admin_field(payload: dict[str, Any], key: str) -> dict[str, Any]:
    sections: list[dict[str, Any]] = payload.get("sections", [])
    for section in sections:
        fields: list[dict[str, Any]] = section.get("fields", [])
        for field in fields:
            if field.get("key") == key:
                return field
    raise AssertionError(f"admin settings field {key!r} was not found")


def test_email_auth_session_and_csrf(client: httpx.Client) -> None:
    email = f"qa-auth-{uuid.uuid4().hex}@example.com"
    session = login_email(client, email)

    me = _ok(client.get("/api/me", headers=session.headers()))
    assert me["user"]["id"] == session.user_id
    assert me["user"]["email"] == email

    language = _ok(
        client.post(
            "/api/account/language",
            headers=session.headers(),
            json={"language": "en"},
        )
    )
    assert language["language"] == "en"


@pytest.mark.parametrize("action", ["trial", "subscription", "gift"])
def test_retired_business_cannot_create_entitlements(client: httpx.Client, action: str) -> None:
    session = login_email(client, f"qa-{action}-{uuid.uuid4().hex}@example.com")
    path = "/api/trial/activate" if action == "trial" else "/api/payments"
    body = {
        "method": "qa",
        "months": 1,
        "tariff_key": "standard",
        "sale_mode": "subscription",
        "gift": action == "gift",
    }
    response = client.post(
        path, headers=session.headers(), json=None if action == "trial" else body
    )
    assert response.status_code == 410
    assert response.json() == {"ok": False, "error": "legacy_business_retired"}
    asyncio.run(_assert_no_entitlements(session.user_id))


def test_retired_payment_webhook_does_not_accept_callbacks() -> None:
    response = httpx.post(f"{WEBHOOK_BASE_URL}/webhook/qa-payment", json={})
    assert response.status_code == 410
    assert response.json() == {"ok": False, "error": "legacy_business_retired"}


def test_admin_settings_save_roundtrip(client: httpx.Client) -> None:
    session = login_email(client, "runes.admin@example.com")
    admin = _ok(client.get("/api/admin/me", headers=session.headers()))
    assert session.user_id in admin["admin_ids"]

    value = f"https://status.qa.example.test/{uuid.uuid4().hex}"
    try:
        saved = _ok(
            client.patch(
                "/api/admin/settings",
                headers=session.headers(),
                json={"updates": {"SERVER_STATUS_URL": value}, "deletes": []},
            )
        )
        assert saved["applied"] >= 1

        settings_payload = _ok(client.get("/api/admin/settings", headers=session.headers()))
        field = _find_admin_field(settings_payload, "SERVER_STATUS_URL")
        assert field["value"] == value
        assert field["overridden"] is True
        assert field["value_source"] == "database_override"
    finally:
        client.patch(
            "/api/admin/settings",
            headers=session.headers(),
            json={"updates": {}, "deletes": ["SERVER_STATUS_URL"]},
        )


def test_remnawave_versions_are_pinned_and_healthy(client: httpx.Client) -> None:
    preset = os.getenv("QA_REMNAWAVE_PRESET", "3.0.0")
    lock_path = REPO_ROOT / "deploy" / "dev" / "remnawave-stands" / preset / "versions.lock.json"
    selected_env = Path(os.getenv("QA_ENV_FILE", str(REPO_ROOT / ".env.remnawave-dev"))).read_text(
        encoding="utf-8"
    )
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    support = json.loads(
        (REPO_ROOT / "backend" / "bot" / "services" / "remnawave_support.json").read_text(
            encoding="utf-8"
        )
    )
    certified = {
        version
        for generation in support["generations"]
        for version in generation["certified_versions"]
    }

    assert preset in certified
    assert lock["remnawave_panel"] == preset
    assert f"REMNAWAVE_DEV_VERSION={lock['remnawave_panel']}" in selected_env
    assert f"REMNAWAVE_NODE_VERSION={lock['remnawave_node']}" in selected_env
    assert f"REMNAWAVE_SUBSCRIPTION_PAGE_VERSION={lock['subscription_page']}" in selected_env

    frontend = httpx.get(FRONTEND_URL, timeout=10.0)
    assert frontend.status_code < 500, frontend.text[:500]

    remnawave = httpx.get(REMNAWAVE_HEALTH_URL, timeout=10.0)
    assert remnawave.status_code == 200, remnawave.text


def test_advertising_guest_auth_import_revision_export_and_archive(client: httpx.Client) -> None:
    admin = login_email(client, "runes.admin@example.com")
    headers = admin.headers()
    created = _ok(
        client.post(
            "/api/admin/ads",
            headers=headers,
            json={
                "source": "QA HTTP advertising",
                "start_param": "qa_" + uuid.uuid4().hex,
                "cost": 0,
            },
        )
    )
    campaign_id = created["campaign"]["id"]
    path = f"/api/admin/ads/{campaign_id}"
    _ok(
        client.post(
            path + "/links",
            headers=headers,
            json={
                "label": "QA guest",
                "destination": "web",
                "landing_path": "/",
                "utm": {"utm_source": "qa_http", "utm_medium": "paid"},
            },
        )
    )
    code = _ok(client.get(path + "/detail", headers=headers))["links"][0]["code"]
    with httpx.Client(base_url=API_BASE_URL, timeout=25) as guest:
        captured = _ok(
            guest.post(
                "/api/advertising/capture",
                json={
                    "code": code,
                    "event_id": uuid.uuid4().hex,
                    "user_id": admin.user_id,
                },
            )
        )
        assert captured["captured"] and captured["context"]["code"] == code
        assert guest.get(path + "/detail").status_code in {401, 403}
        signed_in = login_email(guest, f"qa-ads-{uuid.uuid4().hex}@example.com")
        detail = _ok(client.get(path + "/detail", headers=headers))
        assert detail["report"]["contacts"] == 1 and detail["report"]["registrations"] == 1
        assert detail["touches"][0]["user_id"] == signed_in.user_id
        assert detail["touches"][0]["user_id"] != admin.user_id
        assert detail["report"]["platform"]["clicks"] is None
    mapping = {
        "start": "date",
        "advertisement": "ad",
        "impressions": "views",
        "clicks": "clicks",
        "starts": "starts",
        "cost": "cost",
    }
    preview = _ok(
        client.post(
            path + "/imports/preview",
            headers=headers,
            json={
                "csv": "date,ad,views,clicks,starts,cost\n2026-09-01T00:00:00Z,qa,100,5,1,10\n",
                "mapping": mapping,
                "timezone": "UTC",
                "account": "QA " + uuid.uuid4().hex,
                "granularity": "daily",
                "currency": "RUB",
            },
        )
    )
    batch = preview["batch"]["id"]
    _ok(client.post(path + f"/imports/{batch}/confirm", headers=headers, json={"replace": False}))
    _ok(
        client.post(
            path + "/edit",
            headers=headers,
            json={"name": "QA HTTP advertising", "spend_source": "import"},
        )
    )
    detail = _ok(client.get(path + "/detail", headers=headers))
    assert detail["report"]["platform"]["clicks"] == 5
    assert detail["report"]["currencies"][0]["spend_minor"] == "1000"
    exported = client.get(path + "/export?kind=contacts", headers=headers)
    assert exported.status_code == 200 and "text/csv" in exported.headers["content-type"]
    assert str(signed_in.user_id) in exported.text and "rw_ad_visit" not in exported.text
    _ok(client.post(path + f"/imports/{batch}/revert", headers=headers, json={}))
    detail = _ok(client.get(path + "/detail", headers=headers))
    assert detail["report"]["platform"]["clicks"] is None
    _ok(client.post(path + "/archive", headers=headers, json={}))
    detail = _ok(client.get(path + "/detail", headers=headers))
    assert detail["archived_at"] and detail["report"]["contacts"] == 1
