"""Sign-out of THIS browser deletes the session cookie without revoking the
user's other sessions (token_version stays). The same route without the flag
keeps its existing everywhere behaviour. Deletion sends both Secure and plain
Set-Cookie headers so a cookie set either way is removed; a caller without a
bearer may clear its own cookie, but another website may not force it."""
from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import create_access_token
from app.models.user import User
from tests.conftest import test_engine


@pytest.fixture
async def session_token():
    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(
            User(
                id=uid,
                email=f"logout-{uid.hex[:8]}@mc.local",
                name="Logout Tester",
                role="admin",
                is_active=True,
                token_version=3,
            )
        )
        await s.commit()
    return uid, create_access_token(str(uid), "admin", 3)


def _cookie_sets(resp) -> list[str]:
    return [
        value
        for key, value in resp.headers.multi_items()
        if key.lower() == "set-cookie" and value.startswith("mc_sse_token=")
    ]


def _cookie_parts(cookie: str) -> list[str]:
    return [p.strip().lower() for p in cookie.split(";")]


def _assert_deletes_both_cookie_kinds(resp) -> None:
    cookies = _cookie_sets(resp)
    assert len(cookies) == 2, cookies
    parts = [_cookie_parts(c) for c in cookies]
    assert any("secure" in p for p in parts)
    assert any("secure" not in p for p in parts)
    for p in parts:
        assert "httponly" in p
        assert "samesite=lax" in p
        assert "path=/" in p
        assert "max-age=0" in p


@pytest.mark.asyncio
async def test_device_only_logout_clears_cookie_and_keeps_token_version(client, session_token):
    _uid, token = session_token
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={"Authorization": f"Bearer {token}", "Origin": "http://test"},
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)
    # token_version did not move: the same bearer still works everywhere.
    me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200, me.text


@pytest.mark.asyncio
async def test_device_only_logout_over_https_deletes_secure_cookie(client, session_token):
    from app.main import app as fastapi_app

    _uid, token = session_token
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="https://test") as https:
        resp = await https.post(
            "/api/v1/auth/logout",
            json={"device_only": True},
            headers={"Authorization": f"Bearer {token}", "Origin": "https://test"},
        )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_tls_terminated_in_front_origin_https_when_backend_sees_http(client):
    """Tunnel ends TLS before Caddy: browser Origin https://name:8443, backend
    scheme http. Sec-Fetch-Site decides."""
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={
            "Origin": "https://name:8443",
            "Host": "name:8443",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_tls_terminated_in_front_without_sec_fetch_site_ignores_scheme(client):
    """Without Sec-Fetch-Site: Origin is compared by host and port only."""
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={"Origin": "https://name:8443", "Host": "name:8443"},
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_second_front_address_rewrites_host_uses_sec_fetch_site(client):
    """A second address in front rewrites Host: Origin https://old-name,
    Host name:8443; Sec-Fetch-Site: same-origin allows it."""
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={
            "Origin": "https://old-name",
            "Host": "name:8443",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_sec_fetch_site_same_origin_decides_even_with_another_origin(client):
    """Sec-Fetch-Site is browser-controlled and wins when present."""
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_device_only_logout_without_bearer_clears_this_browser_cookie(client, session_token):
    _uid, token = session_token
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        cookies={"mc_sse_token": token},
        headers={"Origin": "http://test"},
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_device_only_logout_accepts_forwarded_front_host(client):
    """Next dev rewrites /api with changeOrigin and x-forwarded-host; the
    browser origin still names the front host."""
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers={
            "Origin": "http://localhost:3000",
            "X-Forwarded-Host": "localhost:3000",
        },
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
async def test_no_origin_header_is_allowed_as_non_browser_call(client):
    resp = await client.post("/api/v1/auth/logout", json={"device_only": True})
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Referer": "https://evil.example/page"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "none"},
        {"Origin": "http://name:8443", "Host": "name:9999"},
    ],
)
async def test_device_only_logout_refuses_another_website(client, headers):
    resp = await client.post(
        "/api/v1/auth/logout",
        json={"device_only": True},
        headers=headers,
    )
    assert resp.status_code == 403, resp.text
    assert not _cookie_sets(resp)


@pytest.mark.asyncio
async def test_logout_without_the_flag_still_signs_out_everywhere(client, session_token):
    _uid, token = session_token
    resp = await client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://test"},
    )
    assert resp.status_code == 200, resp.text
    _assert_deletes_both_cookie_kinds(resp)
    me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 401, me.text
