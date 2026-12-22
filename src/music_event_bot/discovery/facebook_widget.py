"""Discover events from SociableKIT "Facebook page events" widgets.

Some rooms list shows only on Facebook, which refuses scripted readers, and
embed the same list on their own site through this widget. The widget loads a
plain public JSON file, so the venue's own published list can be read without
touching Facebook.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from music_event_bot.discovery.base import DiscoveryWindow
from music_event_bot.discovery.feeds import _FEED_HEADERS, _clean_feed_html
from music_event_bot.domain.models import DiscoveredEvent

logger = logging.getLogger(__name__)

FEED_URL = "https://data.accentapi.com/feed/{embed_id}.json"


def _epoch(value: Any) -> datetime | None:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, tz=UTC) if seconds > 0 else None


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class FacebookWidgetSource:
    """Events of single-venue Facebook pages, by widget embed ID."""

    name = "facebook-widget"

    def __init__(self, widgets: dict[str, str], client: httpx.AsyncClient | None = None) -> None:
        self.widgets = widgets
        self._client = client

    async def discover(self, window: DiscoveryWindow) -> list[DiscoveredEvent]:
        owned = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0), headers=_FEED_HEADERS, follow_redirects=True
        )
        events: list[DiscoveredEvent] = []
        try:
            for embed_id, location in self.widgets.items():
                try:
                    response = await client.get(FEED_URL.format(embed_id=embed_id))
                    response.raise_for_status()
                    payload = response.json()
                except Exception as exc:
                    logger.warning("Facebook widget %s failed: %s", embed_id, exc)
                    continue
                items = payload.get("events") if isinstance(payload, dict) else None
                if not isinstance(items, list):
                    logger.warning("Facebook widget %s returned no event list", embed_id)
                    continue
                for item in items:
                    event = self._event(item, embed_id, location, window)
                    if event is not None:
                        events.append(event)
        finally:
            if owned:
                await client.aclose()
        return events

    def _event(
        self, item: Any, embed_id: str, location: str, window: DiscoveryWindow
    ) -> DiscoveredEvent | None:
        if not isinstance(item, dict):
            return None
        title = str(item.get("name") or "").strip()
        # A repeating event keeps one event_id; event_time_id is the night.
        item_id = str(item.get("event_time_id") or item.get("event_id") or "").strip()
        starts_at = _epoch(item.get("start_timestamp"))
        if not title or not item_id or starts_at is None:
            return None
        if not window.starts_at <= starts_at <= window.ends_at:
            return None
        ends_at = _utc(item.get("event_end_utc"))
        if ends_at is not None and ends_at <= starts_at:
            ends_at = None
        return DiscoveredEvent(
            source_name=self.name,
            source_event_id=f"{embed_id}:{item_id}",
            title=title,
            # The address comes from the settings: Facebook spells the same
            # room three ways, sometimes as a street address with no name.
            venue=location.split(",", 1)[0].strip(),
            location=location,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=str(window.default_timezone),
            source_url=str(item.get("html_link") or "") or None,
            description=_clean_feed_html(str(item.get("description") or "")) or None,
            # No image on purpose: Facebook signs its image links and they
            # expire, which would leave an announcement with a broken flyer.
            raw={"embed_id": embed_id, "event_id": item.get("event_id")},
        )
