from html import unescape
from xml.etree import ElementTree

from app.services.moderation.facts import Session
from app.services.moderation.kd_alerts import duration, format_card
from app.services.moderation.telegram_format import number, reason_text, registration_period, table


def test_telegram_compact_units_and_numbers():
    assert [duration(x) for x in (0, 9, 600, 3600, 3661)] == [
        "0 с",
        "9 с",
        "10 мин",
        "1 ч",
        "1 ч 1 мин",
    ]
    assert [number(x) for x in (5, 6.0, 6.666667, 0.001)] == ["5", "6", "6,7", "менее 0,1"]
    assert reason_text("20.01.2019 · 52.34801 м · 87.0% · 8.31 с") == (
        "20.01.2019 · 52,3 м · 87% · 8,3 с"
    )
    assert table([("A&B", "2"), ("C", "20")]) == "<pre>A&amp;B   2\nC    20</pre>"
    assert registration_period(0, 70) == "01.01.1970 03:00:00–03:01:10 МСК"
    assert registration_period(0, 86400).endswith("02.01.1970 03:00:00 МСК")


def test_long_card_escapes_player_fields_and_fits_after_html_parsing():
    nick = "<b>👀&" + "👀" * 500
    sid = "76561198000000000"
    team = [str(int(sid) + i) for i in range(1, 11)]
    player = dict(
        steam_name=nick,
        team=team,
        steam_data={"rust_hours_total": 500.013},
        ip_details=dict(city=nick, provider=nick, country_code=nick),
    )
    session = Session(project_id=1, server_id=163, steam_id=sid, connected_at=0)
    start = 1549400400
    evidence = dict(
        signed_at=start * 1000,
        batch_id=9,
        start_s=start,
        end_s=start + 90,
        bans=[dict(id=11, signed_at=start * 1000 - 2180)],
    )
    registration = {
        k: dict(settings={"action": "review"}, evidence=evidence)
        for k in ("P01", "P02", "P18", "P19")
    }
    responses = {
        "details": {
            "payload": {"player": player, "team": [dict(steam_id=x, steam_name=nick) for x in team]}
        },
        "kill-feed": {
            "payload": {
                "results": [dict(id=i, weapon=nick, initiator={"steam_id": sid}) for i in range(5)]
            }
        },
        "reports": {"payload": {"results": [{"reason": str(i) + nick} for i in range(5)]}},
    }
    kills = [dict(weapon=nick, victim=sid, created_at=0, distance=120.12671, head=True)] * 5
    card = format_card(
        session,
        0,
        responses,
        kills,
        [(i, 0) for i in range(5)],
        [(i, {"reason": nick}) for i in range(3)],
        10000,
        registration,
    )
    assert "&lt;b&gt;👀&amp;" in card and "120,1 м" in card and "2,2 с" in card
    assert "500 ч" in card and "0 ч 0 мин" not in card
    assert "серия №9" in card and "в голову" in card and "👥 Команда" in card
    doc = ElementTree.fromstring(
        "<root>" + card.replace("blockquote expandable>", 'blockquote expandable="">') + "</root>"
    )
    visible = "".join(doc.itertext())
    assert len(visible.encode("utf-16-le")) // 2 < 4096
    assert "<b>👀&" in visible and unescape(card).count("Последние смерти") == 1
