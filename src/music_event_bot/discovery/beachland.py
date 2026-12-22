"""Discover events from beachlandballroom.com.

Cleveland's Beachland Ballroom and Tavern sell through Opendate and publish no
calendar feed. Their Webflow site renders everything on the server: /shows
carries one card per show (bill, room, door and show times) beside a hidden
calendar list that is the only place the year appears, and each show's own
page has the write-up that names its genre.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from music_event_bot.discovery.base import DiscoveryWindow
from music_event_bot.discovery.feeds import _FEED_HEADERS, _clean_feed_html
from music_event_bot.discovery.images import is_publishable_image
from music_event_bot.domain.models import DiscoveredEvent

logger = logging.getLogger(__name__)

BASE_URL = "https://www.beachlandballroom.com"
_ADDRESS = "15711 Waterloo Rd, Cleveland, OH 44110"
# Rooms they promote in. Globe Iron is a separate hall across town.
_ROOM_ADDRESSES = {
    "beachland ballroom": _ADDRESS,
    "beachland tavern": _ADDRESS,
    "globe iron": "2325 Elm St, Cleveland, OH 44113",
}

# How much of a write-up is kept. These are full press biographies, and genres
# are matched as plain words: read to the end, a bluegrass band passed the taste
# gate on "acoustic". The opening is where a band says what it is. On
# 2026-12-22 the whole text let 35 of 70 shows through, the opening 20.
_WRITE_UP_CHARS = 400

# Show pages are read a few at a time to stay light on a small venue's site.
_DETAIL_CONCURRENCY = 4

_CALENDAR_SPLIT = 'class="ec-col-item w-dyn-item"'
_CARD_SPLIT = 'class="uui-layout88_item w-dyn-item"'
_LINK_RE = re.compile(r'href="(/shows/[^"?#]+)"')
_DATE_RE = re.compile(r'class="start-date"><div>([^<]+)<')
_TITLE_RE = re.compile(r'<h3 class="event-title[^"]*">([^<]*)<')
_HEADLINER_RE = re.compile(r'<h3 class="headliner[^"]*">([^<]*)<')
_SUPPORT_RE = re.compile(r'<h3 class="artist-field[^"]*">([^<]*)<')
# Exact class: the page keeps a hidden "w-condition-invisible" one that repeats
# the title for entries with no room, such as the bar's holiday hours.
_ROOM_RE = re.compile(r'<div class="text-white">([^<]*)<')
_IMAGE_RE = re.compile(r'<img[^>]+src="([^"]+)"')
_TIME_RE = r"%s:</div><div[^>]*>\s*(\d{1,2}:\d{2}\s*[ap]m)"
_DOORS_RE = re.compile(_TIME_RE % "Doors", re.IGNORECASE)
_SHOW_RE = re.compile(_TIME_RE % "Show", re.IGNORECASE)
_WRITEUP_RE = re.compile(
    r'<div class="uui-text-rich-text white-text w-richtext">(.*?)'
    r'(?=<div class="uui-|<section|<footer|</body)',
    re.DOTALL,
)
# "Website • Instagram • Spotify" under every act; the links do not survive.
_LINK_ROW_RE = re.compile(
    r"^(?:website|insta?gram|facebook|youtube|spotify|apple music|bandcamp|soundcloud|tiktok)"
    r"(?:\s*•.*)?$\n?",
    re.IGNORECASE | re.MULTILINE,
)
_NON_TEXT_RE = re.compile(r"<(style|script)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)


def _first(pattern: re.Pattern[str], text: str) -> str | None:
    match = pattern.search(text)
    return (html.unescape(match.group(1)).strip() or None) if match else None


def _opening(text: str) -> str:
    if len(text) <= _WRITE_UP_CHARS:
        return text
    return text[:_WRITE_UP_CHARS].rsplit(None, 1)[0].rstrip(" ,;:") + "…"


def _dates(page: str) -> dict[str, str]:
    """Show link -> full date, from the hidden calendar list."""
    dates: dict[str, str] = {}
    for chunk in page.split(_CALENDAR_SPLIT)[1:]:
        link, day = _first(_LINK_RE, chunk), _first(_DATE_RE, chunk)
        if link and day:
            dates.setdefault(link, day)
    return dates


def _starts_at(day: str, clock: str, timezone: ZoneInfo) -> datetime | None:
    try:
        parsed = datetime.strptime(f"{day} {clock.replace(' ', '')}", "%B %d, %Y %I:%M%p")
    except ValueError:
        logger.warning("Unreadable Beachland date %r %r", day, clock)
        return None
    return parsed.replace(tzinfo=timezone)


class BeachlandSource:
    """Shows at the Beachland and the rooms it promotes in."""

    name = "beachland"

    def __init__(self, base_url: str = BASE_URL, client: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client

    async def discover(self, window: DiscoveryWindow) -> list[DiscoveredEvent]:
        owned = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0), headers=_FEED_HEADERS, follow_redirects=True
        )
        try:
            response = await client.get(f"{self.base_url}/shows")
            response.raise_for_status()
            page = response.text
            dates = _dates(page)
            cards = page.split(_CARD_SPLIT)[1:]
            if not cards or not dates:
                # The site always lists something, so nothing means its layout
                # changed and this reader needs fixing.
                logger.warning("Beachland listing has no readable shows; layout changed?")
                return []
            listed: dict[str, DiscoveredEvent] = {}
            for card in cards:
                event = self._card(card, dates, window)
                if event is not None:
                    listed.setdefault(event.source_event_id, event)
            semaphore = asyncio.Semaphore(_DETAIL_CONCURRENCY)

            async def with_write_up(event: DiscoveredEvent) -> DiscoveredEvent:
                async with semaphore:
                    text = await self._write_up(client, str(event.source_url))
                parts = [part for part in (event.description, text) if part]
                return replace(event, description="\n\n".join(parts) or None)

            return list(await asyncio.gather(*(with_write_up(e) for e in listed.values())))
        finally:
            if owned:
                await client.aclose()

    def _card(
        self, card: str, dates: dict[str, str], window: DiscoveryWindow
    ) -> DiscoveredEvent | None:
        link, room = _first(_LINK_RE, card), _first(_ROOM_RE, card)
        title = _first(_TITLE_RE, card) or _first(_HEADLINER_RE, card)
        doors, show = _first(_DOORS_RE, card), _first(_SHOW_RE, card)
        clock = show or doors
        # No room means the bar's own opening hours rather than a show.
        if not link or not room or not title or not clock or link not in dates:
            return None
        starts_at = _starts_at(dates[link], clock, window.default_timezone)
        if starts_at is None or not window.starts_at <= starts_at <= window.ends_at:
            return None
        support = _first(_SUPPORT_RE, card)
        headliner = _first(_HEADLINER_RE, card)
        acts = tuple(
            name
            for name in (headliner, *(part.strip() for part in (support or "").split(",")))
            if name
        )
        image = _first(_IMAGE_RE, card)
        address = _ROOM_ADDRESSES.get(room.casefold())
        return DiscoveredEvent(
            source_name=self.name,
            source_event_id=link.rsplit("/", 1)[-1],
            title=title,
            source_url=f"{self.base_url}{link}",
            artist=headliner,
            artists=acts,
            venue=room,
            location=address,
            starts_at=starts_at,
            timezone=str(window.default_timezone),
            description=f"Doors: {doors} / Show: {show}" if doors and show else None,
            image_url=image if is_publishable_image(image) else None,
            raw={"url": f"{self.base_url}{link}"},
            incomplete_reasons=() if address else ("missing location",),
        )

    async def _write_up(self, client: httpx.AsyncClient, url: str) -> str | None:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.debug("Beachland show page failed for %s: %s", url, exc)
            return None
        match = _WRITEUP_RE.search(response.text)
        if match is None:
            return None
        text = _clean_feed_html(_NON_TEXT_RE.sub(" ", match.group(1)))
        return _opening(_LINK_ROW_RE.sub("", text).strip()) or None
