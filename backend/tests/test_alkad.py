import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx2
import pytest

from app.clients.alkad import MAX_IMAGE_BYTES, Alkad
from app.core.config import TelegramSettings

SID = "76561198000000000"
SERVER = uuid4()


def settings(key="test-key"):
    return TelegramSettings(
        alkad_access_token=key,
        alkad_server_uuid=SERVER,
        alkad_image_host="cdn.example.org",
        _secrets_dir=None,
    )


def item(path, age=1, sid=SID):
    return dict(
        steam_id=sid,
        created_at=(datetime.now(UTC) - timedelta(minutes=age)).isoformat(),
        url=f"https://cdn.example.org/{path}?sig=hidden",
    )


def batch(items, status=200):
    return httpx2.Response(
        200,
        headers={"Set-Cookie": "session=test; Domain=panel.alkad.org"},
        json={"results": [{"id": "0", "status": status, "data": {"items": items}}]},
    )


async def test_history_filters_and_caches_only_six_latest_for_exact_player(caplog):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.method == "POST":
            assert (
                request.url == f"https://panel.alkad.org/api/client/servers/{SERVER}/screen/batch"
            )
            assert request.headers["authorization"] == "Bearer test-key"
            assert json.loads(request.content) == {
                "requests": [{"id": "0", "path": f"history/screenshots?steam_id={SID}"}]
            }
            return batch(
                [
                    item("old", 1441),
                    item("wrong", sid="76561198000000001"),
                    item("too-old", 10),
                    item("new", 2, int(SID)),
                    item("new", 3),
                    item("middle", 4),
                    item("last", 5),
                    item("sixth", 8),
                    item("fourth", 6),
                    item("fifth", 7),
                    item("future", -10),
                    None,
                    {},
                    {**item("unknown"), "created_at": "bad"},
                    *[
                        {**item("no"), "url": url}
                        for url in (
                            "https://cdn.example.org.evil.test/x",
                            "https://127.0.0.1/",
                            "https://cdn.example.org:8000/x",
                            "https://user@panel.alkad.org/x",
                            "http://cdn.example.org/x",
                            "https://cdn.example.org@localhost/x",
                            None,
                        )
                    ],
                ]
            )
        assert request.url.host == "cdn.example.org"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx2.Response(200, content=b"\xff\xd8\xff" + request.url.path.encode())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        assert Alkad.configured(http, settings("eyJabc.def.ghi")) is None
        api = Alkad.configured(http, settings())
        assert not await api.screenshots(SID + "&x")
        result = await api.screenshots(SID)
        assert [x.content[3:] for x in result] == [
            b"/new",
            b"/middle",
            b"/last",
            b"/fourth",
            b"/fifth",
            b"/sixth",
        ]
        assert await api.screenshots(SID) == result
    assert len(calls) == 7
    assert "hidden" not in caplog.text and "test-key" not in caplog.text


async def test_no_secrets_in_image_requests_no_redirects_or_oversize():
    def respond(request):
        if request.method == "POST":
            return batch(
                [
                    {**item(path), "url": f"https://panel.alkad.org/{path}"}
                    for path in ("valid", "redirect", "big")
                ]
            )
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if request.url.path == "/redirect":
            return httpx2.Response(302, headers={"Location": "https://example.org"})
        if request.url.path == "/big":
            return httpx2.Response(
                200, headers={"Content-Length": str(MAX_IMAGE_BYTES + 1)}, content=b"\xff\xd8\xff"
            )
        assert request.url.path == "/valid"
        return httpx2.Response(200, content=b"\x89PNG\r\n\x1a\nabc")

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), follow_redirects=True
    ) as http:
        api = Alkad.configured(http, settings())
        (shot,) = await api.screenshots(SID)
        assert shot.mime == "image/png"


@pytest.mark.parametrize("status", [401, 403, 429, 500, "invalid", "inner", "timeout"])
async def test_outage_is_nonfatal_and_backs_off(status, caplog):
    calls = []

    def respond(request):
        calls.append(1)
        if status == "invalid":
            return httpx2.Response(200, content=b"invalid")
        if status == "inner":
            return batch([], 403)
        if status == "timeout":
            raise httpx2.ReadTimeout("test-key")
        return httpx2.Response(status, content=b"test-key", headers={"Retry-After": "125"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, settings())
        assert await api.screenshots(SID) == ()
        assert await api.screenshots("76561198000000001") == ()
    assert len(calls) == 1 and "test-key" not in caplog.text


async def test_panel_session_is_scoped_and_rotated_only_by_batch(caplog):
    seen = []

    def respond(request):
        if request.method == "POST":
            assert request.url.host == "panel.alkad.org"
            assert "authorization" not in request.headers
            seen.append((request.headers["cookie"], request.headers["x-xsrf-token"]))
            response = batch([item("capture")])
            return httpx2.Response(
                200,
                json=response.json(),
                headers=[
                    ("set-cookie", "pterodactyl_session=second; Secure; Path=/"),
                    ("set-cookie", "XSRF-TOKEN=updated%3D; Secure; Path=/"),
                    ("set-cookie", "other=ignored; Secure; Path=/"),
                ],
            )
        assert "cookie" not in request.headers and "x-xsrf-token" not in request.headers
        return httpx2.Response(
            200,
            content=b"\xff\xd8\xffimage",
            headers={"set-cookie": "pterodactyl_session=untrusted; Secure; Path=/"},
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, settings("pterodactyl_session=personal\nXSRF-TOKEN=abc%2B%3D"))
        assert await api.screenshots(SID)
        await api.screenshots("76561198000000001")
        assert "personal" not in repr(api.token) and "personal" not in caplog.text
    assert seen == [
        ("pterodactyl_session=personal; XSRF-TOKEN=abc%2B%3D", "abc+="),
        ("pterodactyl_session=second; XSRF-TOKEN=updated%3D", "updated="),
    ]


async def test_incomplete_or_extra_panel_cookies_are_rejected():
    async with httpx2.AsyncClient() as http:
        for cookie in (
            "pterodactyl_session=only",
            "XSRF-TOKEN=only",
            "remember_web_abc=123",
            "pterodactyl_session=a; XSRF-TOKEN=a%0A",
            "pterodactyl_session=a; XSRF-TOKEN=b; remember_web_abc=123",
        ):
            assert Alkad.configured(http, settings(cookie)) is None


async def test_default_tirify_origin_is_exact_and_receives_no_session():
    host = "tirify-gateway-player-game-telemetry-prod-apps-k3s.tirify.com"

    def respond(request):
        if request.method == "POST":
            assert "cookie" in request.headers
            return batch(
                [
                    {**item("capture"), "url": f"https://{origin}/shot"}
                    for origin in (host, "other.tirify.com", host + ".example.org")
                ]
            )
        assert request.url.host == host
        assert not {"cookie", "x-xsrf-token", "authorization"}.intersection(request.headers)
        return httpx2.Response(200, content=b"\xff\xd8\xffimage")

    cfg = TelegramSettings(
        _secrets_dir=None,
        alkad_server_uuid=SERVER,
        alkad_access_token="pterodactyl_session=test\nXSRF-TOKEN=abc",
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, cfg)
        assert len(await api.screenshots(SID)) == 1


async def test_one_slow_download_does_not_discard_finished_images(monkeypatch):
    monkeypatch.setattr("app.clients.alkad.FETCH_SECONDS", 0.1)
    cancelled = asyncio.Event()

    async def respond(request):
        if request.method == "POST":
            return batch([item("first", 1), item("slow", 2), item("last", 3)])
        if request.url.path == "/slow":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return httpx2.Response(200, content=b"\xff\xd8\xff" + request.url.path.encode())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, settings())
        async with asyncio.timeout(2):
            result = await api.screenshots(SID)
        assert cancelled.is_set()
        assert [x.content[3:] for x in result] == [b"/first", b"/last"]
        assert api.cooldown == 0


@pytest.mark.parametrize("status", [401, 403, 419, "inner", "redirect", 429, 500, "timeout"])
async def test_owner_session_alerts_are_deduplicated_until_recovery(status):
    from pydantic import SecretStr

    from app.workers.notify_telegram import notify_alkad_owner

    cfg = settings().model_copy(update={"alkad_owner_chat_id": 12345678901})
    deliveries = []
    checks = []
    recovered = False

    def respond(request):
        data = json.loads(request.content)
        if request.url.host == "api.telegram.org":
            assert data["chat_id"] == 12345678901
            assert "ALKAD" in data["text"] and "test-key" not in data["text"]
            assert "authorization" not in request.headers and "cookie" not in request.headers
            deliveries.append(data)
            return httpx2.Response(200, json={"ok": True, "result": {"message_id": 7}})
        checks.append(data["requests"][0]["path"])
        if recovered:
            return batch([item("no-download")])
        if status == "inner":
            return batch([], 403)
        if status == "redirect":
            return httpx2.Response(302, headers={"Location": "/auth/login"})
        if status == "timeout":
            raise httpx2.ReadTimeout("test-key")
        return httpx2.Response(status, content=b"test-key")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, cfg)
        token = SecretStr("test")
        await notify_alkad_owner(http, token, api)
        await notify_alkad_owner(http, token, api)
        assert checks == ["history/screenshots?"]
        if status in (429, 500, "timeout"):
            assert not deliveries
            return
        assert len(deliveries) == 1
        api.cooldown = 0
        await api.screenshots(SID)
        await notify_alkad_owner(http, token, api)
        assert len(deliveries) == 1
        recovered = True
        api.next_check = api.cooldown = 0
        await notify_alkad_owner(http, token, api)
        assert api.failure is None
        recovered = False
        await api.screenshots(SID)
        await notify_alkad_owner(http, token, api)
        assert len(deliveries) == 2


async def test_owner_alert_delivery_retries_without_polling_alkad_again():
    from pydantic import SecretStr

    from app.workers.notify_telegram import notify_alkad_owner

    requests = []

    def respond(request):
        requests.append(request.url.host)
        if request.url.host == "panel.alkad.org":
            return httpx2.Response(419)
        if len(requests) == 2:
            return httpx2.Response(429, json={"parameters": {"retry_after": 180}})
        return httpx2.Response(200, json={"ok": True, "result": {"message_id": 7}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, settings())
        token = SecretStr("test")
        await notify_alkad_owner(http, token, api)
        assert not requests
        api.owner = 12345
        now = asyncio.get_running_loop().time()
        await notify_alkad_owner(http, token, api)
        assert api.failure.retry_at >= now + 180
        await notify_alkad_owner(http, token, api)
        assert len(requests) == 2
        api.failure.retry_at = 0
        await notify_alkad_owner(http, token, api)
        assert api.failure.notified
        assert requests == ["panel.alkad.org", "api.telegram.org", "api.telegram.org"]


async def test_only_stalled_images_retry_once_within_original_deadline(monkeypatch):
    monkeypatch.setattr("app.clients.alkad.FETCH_SECONDS", 0.2)
    calls = []

    async def respond(request):
        if request.method == "POST":
            return batch([item("ok", 1), item("slow", 2), item("denied", 3)])
        path = request.url.path
        calls.append(path)
        if path == "/denied":
            return httpx2.Response(403)
        if path == "/slow" and calls.count(path) == 1:
            await asyncio.Event().wait()
        return httpx2.Response(200, content=b"\xff\xd8\xff" + path.encode())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        api = Alkad.configured(http, settings())
        async with asyncio.timeout(1):
            shots = await api.screenshots(SID)
        assert [x.content[3:] for x in shots] == [b"/ok", b"/slow"]
        assert sorted(calls) == ["/denied", "/ok", "/slow", "/slow"]
        assert api.failure is None
