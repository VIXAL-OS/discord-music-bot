from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from music_event_bot.config import Settings
from music_event_bot.discovery.beachland import BeachlandSource, _opening
from music_event_bot.discovery.facebook_widget import FEED_URL, FacebookWidgetSource


def _calendar(link: str, day: str) -> str:
    return (
        '<div role="listitem" class="ec-col-item w-dyn-item">'
        f'<div class="start-date"><div>{day}</div></div>'
        f'<a href="/shows/{link}" class="webflow-link"></a></div>'
    )


def _card(link: str, title: str, support: str = "", room: str | None = "Beachland Ballroom") -> str:
    venue = (
        f'<div class="text-white">{room}</div>'
        if room
        else f'<div class="text-white w-condition-invisible">{title}</div>'
    )
    return (
        '<div role="listitem" class="uui-layout88_item w-dyn-item">'
        f'<a href="/shows/{link}"><img alt="" src="https://cdn.example.com/{link}.jpeg"/>'
        f'<h3 class="event-title w-condition-invisible">{title}</h3>'
        f'<h3 class="headliner">{title}</h3><h3 class="artist-field">{support}</h3>{venue}'
        '<div class="big">Doors:</div><div class="big">7:00 pm</div><div>/</div>'
        '<div class="big">Show:</div><div class="big">8:00 pm</div></a></div>'
    )


_LISTING = "".join(
    (
        _calendar("loud-12-jul", "July 12, 2026"),
        _calendar("hours-13-jul", "July 13, 2026"),
        _calendar("later-12-dec", "December 12, 2026"),
        _card("loud-12-jul", "Loud &amp; Co", "Second Act, Third Act"),
        _card("loud-12-jul", "Loud &amp; Co", "Second Act, Third Act"),
        _card("hours-13-jul", "Bar Hours", room=None),
        _card("later-12-dec", "Out Of Window"),
    )
)
_DETAIL = (
    '<div class="uui-text-rich-text white-text w-richtext"><style>p{}</style>'
    "<p>Thrash metal from Akron.</p><p>Website • Instagram • Spotify</p></div>"
    '<div class="uui-space-medium"></div><p>footer</p>'
)


@pytest.mark.asyncio
async def test_beachland_reads_the_listing_and_each_show_page(discovery_window) -> None:
    with respx.mock(assert_all_called=True) as router:
        router.get("https://www.beachlandballroom.com/shows").respond(200, text=_LISTING)
        router.get("https://www.beachlandballroom.com/shows/loud-12-jul").respond(200, text=_DETAIL)
        async with httpx.AsyncClient() as client:
            (event,) = await BeachlandSource(client=client).discover(discovery_window)

    assert event.title == "Loud & Co"
    assert event.artists == ("Loud & Co", "Second Act", "Third Act")
    assert (event.venue, event.location) == (
        "Beachland Ballroom",
        "15711 Waterloo Rd, Cleveland, OH 44110",
    )
    # Show time, not doors, in Cleveland's summer time.
    assert event.starts_at.astimezone(UTC) == datetime(2026, 7, 13, 0, 0, tzinfo=UTC)
    assert event.description == "Doors: 7:00 pm / Show: 8:00 pm\n\nThrash metal from Akron."
    assert event.image_url == "https://cdn.example.com/loud-12-jul.jpeg"


def test_only_the_opening_of_a_write_up_is_kept() -> None:
    assert _opening("Short and loud.") == "Short and loud."
    long = _opening("thrash metal " * 100 + "acoustic")
    assert len(long) <= 401 and long.endswith("…") and "acoustic" not in long


@pytest.mark.asyncio
async def test_beachland_warns_when_the_layout_changes(discovery_window, caplog) -> None:
    with respx.mock:
        respx.get("https://www.beachlandballroom.com/shows").respond(200, text="<p>new site</p>")
        async with httpx.AsyncClient() as client:
            assert await BeachlandSource(client=client).discover(discovery_window) == []
    assert "layout changed" in caplog.text


def _night(night: str, day: int, **overrides: Any) -> dict[str, Any]:
    return {
        "event_id": "100",
        "event_time_id": night,
        "name": "Doom Night @ The Auricle",
        "start_timestamp": str(int(datetime(2026, 7, day, 0, 0, tzinfo=UTC).timestamp())),
        "event_end_utc": f"2026-07-{day}T03:00:00.000Z",
        "description": "<div>Sludge &amp; doom</div><div>21+</div>",
        "location": "The Auricle - Venue & Bar",
        "html_link": f"https://www.facebook.com/events/{night}",
        "image": "https://scontent.example.fbcdn.net/flyer.png?oe=ABC",
        **overrides,
    }


@pytest.mark.asyncio
async def test_facebook_widget_keeps_each_night_and_skips_expiring_images(
    discovery_window, caplog
) -> None:
    address = "The Auricle, 201 Cleveland Ave NW, Canton, OH 44702"
    events = [_night("1", 11), _night("2", 18), _night("3", 20, start_timestamp=""), "junk"]
    with respx.mock(assert_all_called=True) as router:
        router.get(FEED_URL.format(embed_id="7")).respond(500)
        router.get(FEED_URL.format(embed_id="55840")).respond(200, json={"events": events})
        async with httpx.AsyncClient() as client:
            found = await FacebookWidgetSource({"7": "X, Y", "55840": address}, client).discover(
                discovery_window
            )

    assert [event.source_event_id for event in found] == ["55840:1", "55840:2"]
    assert (found[0].venue, found[0].location) == ("The Auricle", address)
    assert found[0].ends_at == datetime(2026, 7, 11, 3, 0, tzinfo=UTC)
    assert found[0].description == "Sludge & doom\n21+"
    assert found[0].image_url is None
    assert "Facebook widget 7 failed" in caplog.text


@pytest.mark.parametrize("bad", ["[]", "nope", '{"abc": "Venue, City"}', '{"1": "No address"}'])
def test_facebook_widgets_setting_is_checked(bad: str) -> None:
    with pytest.raises(ValueError, match="facebook_widgets"):
        _ = Settings(_env_file=None, facebook_widgets=bad).facebook_widget_map
