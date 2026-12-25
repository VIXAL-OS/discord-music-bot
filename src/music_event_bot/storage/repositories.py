from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from music_event_bot.domain.geography import GeoPoint, haversine_miles
from music_event_bot.domain.metros import Hub, venue_point
from music_event_bot.domain.models import (
    DiscoveredEvent,
    EventRecord,
    EventStatus,
    ScoreResult,
    TasteProfile,
    UpsertResult,
)
from music_event_bot.domain.normalization import (
    canonical_fingerprint,
    headliner_from_title,
    normalize_genres,
    normalize_text,
    normalize_url,
    normalize_venue,
    strip_tour_suffix,
)
from music_event_bot.domain.same_show import (
    SAME_SHOW_WINDOW_MINUTES,
    titles_describe_one_show,
)
from music_event_bot.domain.scoring import score_event
from music_event_bot.domain.venues import VenueAliases, VenueCoordinates, same_locality
from music_event_bot.storage.database import Database

logger = logging.getLogger(__name__)

# Sources where a person asked for that specific show.
HUMAN_SOURCES = frozenset({"manual", "request"})

# Which row a newly arrived listing joins when several describe its show: the
# one that reached the outside world first. Rejected and expired rows are not
# here, and are never joined.
_SAME_SHOW_RANK = {
    EventStatus.PUBLISHED.value: 0,
    EventStatus.PUBLISH_FAILED.value: 1,
    EventStatus.APPROVED.value: 2,
    EventStatus.PENDING_REVIEW.value: 3,
    EventStatus.DISCOVERED.value: 4,
    EventStatus.INCOMPLETE.value: 5,
    EventStatus.SUPERSEDED.value: 6,
}

# A festival or a short run sells each day as its own listing under one title.
# Once one day is approved, the others this close to it are the same event.
# Closer than half a day is an early and a late set on one night, which are
# separate tickets and stay separate.
_SAME_EVENT_DAYS = 4
_SAME_EVENT_MIN_HOURS = 12


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def _parse_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _coordinates_from_ticketmaster_raw(raw: Any) -> GeoPoint | None:
    if not isinstance(raw, dict):
        return None
    embedded = raw.get("_embedded", {})
    if not isinstance(embedded, dict):
        return None
    venues = embedded.get("venues", [])
    if not venues or not isinstance(venues[0], dict):
        return None
    location = venues[0].get("location", {})
    if not isinstance(location, dict):
        return None
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    if latitude is None or longitude is None:
        return None
    try:
        return GeoPoint(float(latitude), float(longitude))
    except (TypeError, ValueError):
        return None


def _event_from_row(row: aiosqlite.Row) -> EventRecord:
    return EventRecord(
        id=row["id"],
        title=row["title"],
        artist=row["artist"],
        artists=tuple(json.loads(row["artists_json"])),
        venue=row["venue"],
        location=row["location"],
        starts_at=_parse_datetime(row["starts_at"]),
        ends_at=_parse_datetime(row["ends_at"]),
        timezone=row["timezone"],
        url=row["url"],
        image_url=row["image_url"],
        description=row["description"],
        genres=tuple(json.loads(row["genres_json"])),
        status=EventStatus(row["status"]),
        score=int(row["score"]),
        match_reasons=tuple(json.loads(row["match_reasons_json"])),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        venue_latitude=row["venue_latitude"],
        venue_longitude=row["venue_longitude"],
    )


def _same_run(first: EventRecord, second: EventRecord) -> bool:
    """Whether two stops are close enough in time to be one tour."""
    return (
        first.starts_at is not None
        and second.starts_at is not None
        and abs((first.starts_at - second.starts_at).days) <= 120
    )


def _nearest_for_a_hub(
    record: EventRecord, tour: Sequence[EventRecord], hubs: tuple[Hub, ...]
) -> bool:
    """Whether no other stop of the tour is nearer to one of the hubs."""

    def reach(stop: EventRecord, hub: Hub) -> float | None:
        return hub.distance_to(
            venue_point(stop.venue_latitude, stop.venue_longitude, stop.location)
        )

    for hub in hubs:
        own = reach(record, hub)
        if own is not None and not any(
            _same_run(record, stop) and (other := reach(stop, hub)) is not None and other < own
            for stop in tour
        ):
            return True
    return False


class EventRepository:
    def __init__(
        self, database: Database, venue_aliases: VenueAliases | None = None
    ) -> None:
        self.database = database
        self.venue_aliases = venue_aliases or VenueAliases()

    def _venue_key(self, venue: str | None) -> str:
        return normalize_venue(venue, self.venue_aliases.entries)

    def _fingerprint(self, event: DiscoveredEvent) -> str:
        return canonical_fingerprint(
            event.title,
            event.venue,
            event.starts_at,
            source_name=event.source_name,
            source_event_id=event.source_event_id,
            venue_aliases=self.venue_aliases.entries,
        )

    async def _resync_fingerprint(
        self, connection: aiosqlite.Connection, event_id: str
    ) -> None:
        """Rewrite the stored fingerprint after the fields it is built from change.

        The fingerprint is derived from title, venue and start, and every one of
        those gets corrected after first sight -- most often when a location
        arrives late and a row that was ingested with no venue finally gets one.
        Leaving the key frozen at first-sight values silently removes the row
        from dedupe forever: the lookup in upsert_discovered can never find it
        again, so the next source describing that same show creates a second
        event and a second review card.

        A collision means the row has become a genuine duplicate of one that
        already exists. Merging here would have to reconcile reviews,
        publications and RSVPs mid-ingest, so the key is left stale and the pair
        is logged for `music-event-bot dedupe` to resolve deliberately.
        """
        cursor = await connection.execute(
            "SELECT fingerprint, title, venue, starts_at FROM events WHERE id = ?",
            (event_id,),
        )
        row = await cursor.fetchone()
        if row is None or row["starts_at"] is None:
            return
        current = canonical_fingerprint(
            row["title"],
            row["venue"],
            datetime.fromisoformat(row["starts_at"]),
            source_name="",
            source_event_id="",
            venue_aliases=self.venue_aliases.entries,
        )
        if current == row["fingerprint"]:
            return
        try:
            await connection.execute(
                "UPDATE events SET fingerprint = ? WHERE id = ?", (current, event_id)
            )
        except sqlite3.IntegrityError:
            logger.info(
                "Event %s (%s) now fingerprints identically to an existing event; "
                "leaving its key stale -- run `music-event-bot dedupe` to merge them",
                event_id,
                row["title"],
            )

    async def upsert_discovered(
        self, event: DiscoveredEvent, score: ScoreResult
    ) -> UpsertResult:
        now = _now()
        fingerprint = self._fingerprint(event)
        genres = normalize_genres(event.genres)
        incomplete = set(event.incomplete_reasons)
        if event.starts_at is None:
            incomplete.add("missing start time")
        if not event.venue:
            incomplete.add("missing venue")
        if not event.location:
            incomplete.add("missing location")
        desired_status = (
            EventStatus.INCOMPLETE if incomplete else EventStatus.PENDING_REVIEW
        )

        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = await connection.execute(
                    """
                    SELECT e.* FROM events e
                    JOIN event_sources s ON s.event_id = e.id
                    WHERE s.source_name = ? AND s.source_event_id = ?
                    """,
                    (event.source_name, event.source_event_id),
                )
                existing = await cursor.fetchone()
                created = False
                source_created = False

                if existing:
                    event_id = existing["id"]
                    await connection.execute(
                        """
                        UPDATE event_sources
                        SET source_url = ?, raw_json = ?, last_observed_at = ?
                        WHERE source_name = ? AND source_event_id = ?
                        """,
                        (
                            normalize_url(event.source_url),
                            json.dumps(event.raw, sort_keys=True, default=str),
                            now.isoformat(),
                            event.source_name,
                            event.source_event_id,
                        ),
                    )
                    if existing["status"] in {
                        EventStatus.DISCOVERED.value,
                        EventStatus.PENDING_REVIEW.value,
                        EventStatus.INCOMPLETE.value,
                    }:
                        await self._update_discovered_fields(
                            connection, event_id, event, genres, score, desired_status, now
                        )
                        await self._resync_fingerprint(connection, event_id)
                else:
                    cursor = await connection.execute(
                        "SELECT * FROM events WHERE fingerprint = ?", (fingerprint,)
                    )
                    canonical = await cursor.fetchone()
                    if canonical is None:
                        canonical = await self._find_same_show(connection, event)
                    if canonical:
                        event_id = canonical["id"]
                        # Someone asking for a stop the tour dedupe set aside
                        # overrules it. Without this the request was matched to
                        # the superseded row and quietly went nowhere.
                        reopened = (
                            canonical["status"] == EventStatus.SUPERSEDED.value
                            and event.source_name in HUMAN_SOURCES
                        )
                        if reopened:
                            await connection.execute(
                                "UPDATE events SET status = ? WHERE id = ?",
                                (desired_status.value, event_id),
                            )
                        if reopened or canonical["status"] in {
                            EventStatus.DISCOVERED.value,
                            EventStatus.PENDING_REVIEW.value,
                            EventStatus.INCOMPLETE.value,
                        }:
                            await self._fill_missing_fields(
                                connection, event_id, event, genres, score, desired_status, now
                            )
                            await self._resync_fingerprint(connection, event_id)
                    else:
                        event_id = str(uuid.uuid4())
                        await connection.execute(
                            """
                            INSERT INTO events(
                                id, fingerprint, title, title_normalized, artist,
                                artists_json, venue,
                                venue_normalized, location, starts_at, ends_at, timezone,
                                url, image_url, description, genres_json, status, score,
                                match_reasons_json, created_at, updated_at,
                                venue_latitude, venue_longitude
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                            )
                            """,
                            (
                                event_id,
                                fingerprint,
                                event.title.strip(),
                                normalize_text(event.title),
                                event.artist,
                                json.dumps(list(event.artists)),
                                event.venue,
                                self._venue_key(event.venue),
                                event.location,
                                _iso(event.starts_at),
                                _iso(event.ends_at),
                                event.timezone,
                                normalize_url(event.source_url),
                                normalize_url(event.image_url),
                                event.description,
                                json.dumps(genres),
                                desired_status.value,
                                score.score,
                                json.dumps(score.reasons),
                                now.isoformat(),
                                now.isoformat(),
                                event.venue_latitude,
                                event.venue_longitude,
                            ),
                        )
                        created = True

                    await connection.execute(
                        """
                        INSERT INTO event_sources(
                            event_id, source_name, source_event_id, source_url,
                            raw_json, last_observed_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            event.source_name,
                            event.source_event_id,
                            normalize_url(event.source_url),
                            json.dumps(event.raw, sort_keys=True, default=str),
                            now.isoformat(),
                        ),
                    )
                    source_created = True

                await connection.execute(
                    """
                    INSERT INTO reviews(event_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(event_id) DO NOTHING
                    """,
                    (event_id, now.isoformat()),
                )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise

        stored = await self.get_event(event_id)
        if stored is None:
            raise RuntimeError(f"Event {event_id} disappeared after upsert")
        return UpsertResult(stored, created=created, source_created=source_created)

    async def _find_same_show(
        self, connection: aiosqlite.Connection, event: DiscoveredEvent
    ) -> aiosqlite.Row | None:
        """The stored row this listing is another description of, if any.

        The fingerprint only matches an identical title, venue and start
        minute. Two feeds rarely agree on all three: one bills the headliner
        and the other the whole lineup, one quotes doors and the other
        showtime. Each mismatch used to become a second row and a second
        review card, and the reviewer rejected those by hand as duplicates,
        or missed one and the show was announced twice.

        A match needs the same venue key, starts within the same-show window,
        and titles that describe one bill. Different bills in one building at
        one hour keep their own rows, and so do an early and a late set.

        A rejected or expired row never absorbs a listing. Measured on ten
        weeks of arrivals, a second listing of a rejected show was approved
        six times, months after the first was turned down; folding it into
        the rejected row would have hidden each of those for good. So a show
        that was said no to can still come back under another title, and a
        person asking for one always gets it in front of the reviewers.
        """
        venue_key = self._venue_key(event.venue)
        if event.starts_at is None or not venue_key:
            return None
        iso = _iso(event.starts_at)
        cursor = await connection.execute(
            """
            SELECT * FROM events
            WHERE venue_normalized = ? AND starts_at IS NOT NULL
              AND datetime(starts_at) BETWEEN datetime(?, ?) AND datetime(?, ?)
            """,
            (
                venue_key,
                iso,
                f"-{SAME_SHOW_WINDOW_MINUTES} minutes",
                iso,
                f"+{SAME_SHOW_WINDOW_MINUTES} minutes",
            ),
        )
        best: aiosqlite.Row | None = None
        best_rank: tuple[int, float] | None = None
        for row in await cursor.fetchall():
            if row["status"] not in _SAME_SHOW_RANK:
                continue
            if not titles_describe_one_show(event.title, row["title"]):
                continue
            gap = abs(
                (datetime.fromisoformat(row["starts_at"]) - event.starts_at).total_seconds()
            )
            rank = (_SAME_SHOW_RANK[row["status"]], gap)
            if best_rank is None or rank < best_rank:
                best, best_rank = row, rank
        if best is not None:
            logger.info(
                "Listing %r from %s is the same show as stored %r (%s); adding it as a source",
                event.title,
                event.source_name,
                best["title"],
                best["status"],
            )
        return best

    async def _update_discovered_fields(
        self,
        connection: aiosqlite.Connection,
        event_id: str,
        event: DiscoveredEvent,
        genres: tuple[str, ...],
        score: ScoreResult,
        status: EventStatus,
        now: datetime,
    ) -> None:
        await connection.execute(
            """
            UPDATE events SET
                title = ?, title_normalized = ?, artist = ?, artists_json = ?, venue = ?,
                venue_normalized = ?, location = ?, starts_at = ?, ends_at = ?,
                timezone = ?, url = ?, image_url = ?, description = ?, genres_json = ?,
                venue_latitude = COALESCE(?, venue_latitude),
                venue_longitude = COALESCE(?, venue_longitude),
                status = ?, score = ?, match_reasons_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                event.title.strip(),
                normalize_text(event.title),
                event.artist,
                json.dumps(list(event.artists)),
                event.venue,
                self._venue_key(event.venue),
                event.location,
                _iso(event.starts_at),
                _iso(event.ends_at),
                event.timezone,
                normalize_url(event.source_url),
                normalize_url(event.image_url),
                event.description,
                json.dumps(genres),
                event.venue_latitude,
                event.venue_longitude,
                status.value,
                score.score,
                json.dumps(score.reasons),
                now.isoformat(),
                event_id,
            ),
        )

    async def _fill_missing_fields(
        self,
        connection: aiosqlite.Connection,
        event_id: str,
        event: DiscoveredEvent,
        genres: tuple[str, ...],
        score: ScoreResult,
        status: EventStatus,
        now: datetime,
    ) -> None:
        await connection.execute(
            """
            UPDATE events SET
                artist = COALESCE(artist, ?),
                artists_json = CASE WHEN artists_json = '[]' THEN ? ELSE artists_json END,
                venue = COALESCE(venue, ?),
                venue_normalized = CASE WHEN venue_normalized = '' THEN ? ELSE venue_normalized END,
                location = COALESCE(location, ?),
                starts_at = COALESCE(starts_at, ?),
                ends_at = COALESCE(ends_at, ?),
                timezone = COALESCE(timezone, ?),
                url = COALESCE(url, ?),
                image_url = COALESCE(image_url, ?),
                description = COALESCE(description, ?),
                venue_latitude = COALESCE(venue_latitude, ?),
                venue_longitude = COALESCE(venue_longitude, ?),
                genres_json = CASE WHEN genres_json = '[]' THEN ? ELSE genres_json END,
                status = CASE WHEN status = 'incomplete' THEN ? ELSE status END,
                score = MAX(score, ?),
                match_reasons_json = CASE WHEN score < ? THEN ? ELSE match_reasons_json END,
                updated_at = ?
            WHERE id = ?
            """,
            (
                event.artist,
                json.dumps(list(event.artists)),
                event.venue,
                self._venue_key(event.venue),
                event.location,
                _iso(event.starts_at),
                _iso(event.ends_at),
                event.timezone,
                normalize_url(event.source_url),
                normalize_url(event.image_url),
                event.description,
                event.venue_latitude,
                event.venue_longitude,
                json.dumps(genres),
                status.value,
                score.score,
                score.score,
                json.dumps(score.reasons),
                now.isoformat(),
                event_id,
            ),
        )

    async def get_event(self, event_id: str) -> EventRecord | None:
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT * FROM events WHERE id = ?", (event_id,))
            row = await cursor.fetchone()
            return _event_from_row(row) if row else None

    async def list_events(
        self,
        *statuses: EventStatus,
        venue: str | None = None,
        on_date: date | None = None,
    ) -> list[EventRecord]:
        """Stored events, optionally narrowed to one venue and one local date.

        The curator tasks that write onto the shared calendar use this to ask
        "does the bot already carry this show?" before adding an entry. Asking
        by venue and night rather than by title is the point: the titles are
        exactly what the sources disagree about.
        """
        where = ""
        parameters: tuple[str, ...] = ()
        if statuses:
            where = f"WHERE status IN ({','.join('?' for _ in statuses)}) "
            parameters = tuple(status.value for status in statuses)
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                f"SELECT * FROM events {where}ORDER BY starts_at IS NULL, starts_at",
                parameters,
            )
            records = [_event_from_row(row) for row in await cursor.fetchall()]

        # The venue match is computed here rather than pushed into SQL against
        # venue_normalized. That column holds whatever the rules produced when
        # the row was first written, so a row predating an alias still carries
        # the old key -- and those are precisely the rows a caller asking "does
        # the bot already have this show?" must not miss. Returning nothing is
        # the dangerous answer here: it is the one that says "go ahead and add
        # it" and creates the duplicate.
        if venue is not None:
            wanted = self._venue_key(venue)
            records = [
                record for record in records if self._venue_key(record.venue) == wanted
            ]
        if on_date is not None:
            records = [
                record for record in records if self._local_date(record) == on_date
            ]
        return records

    @staticmethod
    def _local_date(record: EventRecord) -> date | None:
        """The calendar day a show falls on where it happens, not in UTC.

        A 9pm Pittsburgh show is stored as 01:00 UTC the next day, so filtering
        on the UTC date would file half the listings under the wrong night.
        """
        if record.starts_at is None:
            return None
        zone = record.timezone
        if zone:
            try:
                return record.starts_at.astimezone(ZoneInfo(zone)).date()
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return record.starts_at.date()

    async def list_review_queue(self) -> list[EventRecord]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT * FROM events
                WHERE status IN ('pending_review', 'incomplete', 'publish_failed')
                ORDER BY EXISTS(
                    SELECT 1 FROM event_sources s
                    WHERE s.event_id = events.id
                      AND s.source_name IN ('manual', 'request')
                ) DESC, score DESC, starts_at IS NULL, starts_at, id
                """
            )
            return [_event_from_row(row) for row in await cursor.fetchall()]

    async def dedupe_tour_events(
        self, home: GeoPoint, max_radius_miles: int, hubs: tuple[Hub, ...] = ()
    ) -> int:
        """Keep only the closest stop of each artist's tour among undecided events.

        Tours are grouped by normalized headliner (falling back to the
        "artist match: X" reason for lineup-less title matches). Approved and
        published stops anchor their group: undecided siblings farther than
        the anchor are superseded, but a strictly closer sibling survives so
        the reviewer can catch a wrong pick. Guards: same-venue siblings are
        kept (multi-night runs), stops more than 120 days apart are separate
        engagements, and human-requested events are never touched.

        A leg with no decided stop of its own is judged on its own, by its
        nearest undecided stop. A show published from last year's leg used to
        count as the group's anchor, and since nothing in the new leg is
        within 120 days of it, every stop of the new leg stayed in the queue.

        Last, the other days of something already approved are retired: the
        same title at the same venue within a few days of an approved or
        published row is another day of that festival or run, not a new
        event. Both days stay only if both are approved before this runs
        again, or the second is asked for by hand.

        Each hub also keeps its own nearest stop, so a Cleveland date is not
        lost to a Pittsburgh one when members live near both.

        Siblings used to be deleted outright. Discovery then failed to find
        them by source id the next night and inserted them again as fresh
        review rows, so the same farther stops cycled through the queue every
        day -- and on a night the run crashed before this step, they stayed
        there for the reviewer to reject by hand.
        """
        async with self.database.connect() as connection:
            # Human-initiated events (slash submissions, @mention requests)
            # are exempt: someone asked for that specific stop.
            cursor = await connection.execute(
                """
                SELECT * FROM events
                WHERE status IN ('discovered', 'pending_review', 'incomplete')
                  AND id NOT IN (
                    SELECT event_id FROM event_sources
                    WHERE source_name IN ('manual', 'request')
                  )
                """
            )
            candidates = [_event_from_row(row) for row in await cursor.fetchall()]
            cursor = await connection.execute(
                "SELECT * FROM events "
                "WHERE status IN ('approved', 'published', 'publish_failed')"
            )
            anchors = [_event_from_row(row) for row in await cursor.fetchall()]

        def billed_key(event: EventRecord) -> str:
            if event.artist:
                return strip_tour_suffix(event.artist)
            for name in event.artists:
                normalized = strip_tour_suffix(name)
                if normalized:
                    return normalized
            return ""

        def matched_key(event: EventRecord) -> str:
            for reason in event.match_reasons:
                if reason.startswith("artist match: "):
                    return normalize_text(reason[len("artist match: ") :])
            return ""

        def artist_key(event: EventRecord) -> str:
            return billed_key(event) or matched_key(event)

        # Calendar and venue-feed rows usually carry no artist field at all,
        # only a title, so they were never grouped: an ICS "WINDHAND w/ Sonja"
        # sat beside a published Ticketmaster "Windhand" untouched. A title
        # can only JOIN a tour some row's artist field established, though --
        # two local parties that merely share a series name must not be
        # allowed to supersede each other.
        established = {key for event in (*candidates, *anchors) if (key := artist_key(event))}

        # The title's headliner is asked before the "artist match" reason:
        # that reason names whichever followed act is on the bill, and when
        # it is the support, the row was filed under the support's name and
        # never met the other stops of the headliner's tour.
        def group_key(event: EventRecord) -> str:
            key = billed_key(event)
            if key:
                return key
            from_title = headliner_from_title(event.title)
            if from_title in established:
                return from_title
            return matched_key(event)

        def distance(record: EventRecord) -> float:
            if record.venue_latitude is None or record.venue_longitude is None:
                return float(max_radius_miles) * 10
            return haversine_miles(
                home, GeoPoint(record.venue_latitude, record.venue_longitude)
            )

        grouped: dict[str, list[EventRecord]] = {}
        for event in candidates:
            key = group_key(event)
            if key:
                grouped.setdefault(key, []).append(event)
        anchors_by_key: dict[str, list[EventRecord]] = {}
        for event in anchors:
            key = group_key(event)
            if key in grouped:
                anchors_by_key.setdefault(key, []).append(event)

        to_supersede: list[str] = []

        def judge(
            kept: list[EventRecord], rest: list[EventRecord], tour: list[EventRecord]
        ) -> None:
            for record in rest:
                leg = [k for k in kept if _same_run(record, k)]
                if not leg:
                    continue
                if record.venue and normalize_text(record.venue) in {
                    normalize_text(k.venue) for k in leg if k.venue
                }:
                    continue
                if distance(record) > min(distance(k) for k in leg) and not _nearest_for_a_hub(
                    record, tour, hubs
                ):
                    to_supersede.append(record.id)

        for key, siblings in grouped.items():
            decided = anchors_by_key.get(key, [])
            tour = [*decided, *siblings]
            dated = [record for record in siblings if record.starts_at is not None]
            judge(decided, dated, tour)
            # Legs no decided stop belongs to: the nearest undecided stop of
            # each stands in as its anchor.
            open_stops = sorted(
                (
                    record
                    for record in dated
                    if not any(_same_run(record, anchor) for anchor in decided)
                ),
                key=lambda r: (distance(r), r.starts_at.isoformat() if r.starts_at else "~"),
            )
            while len(open_stops) > 1:
                nearest, *others = open_stops
                judge([nearest], [r for r in others if _same_run(r, nearest)], tour)
                open_stops = [r for r in others if not _same_run(r, nearest)]

        # Other days of something already approved.
        approved_days: dict[tuple[str, str], list[datetime]] = {}
        for anchor in anchors:
            venue_key = self._venue_key(anchor.venue)
            if venue_key and anchor.starts_at is not None:
                approved_days.setdefault(
                    (venue_key, normalize_text(anchor.title)), []
                ).append(anchor.starts_at)
        already = set(to_supersede)
        nearest_day = timedelta(hours=_SAME_EVENT_MIN_HOURS)
        window = timedelta(days=_SAME_EVENT_DAYS)
        for record in candidates:
            if record.id in already or record.starts_at is None:
                continue
            days = approved_days.get(
                (self._venue_key(record.venue), normalize_text(record.title)), []
            )
            if any(nearest_day <= abs(record.starts_at - day) <= window for day in days):
                to_supersede.append(record.id)
        if to_supersede:
            async with self.database.connect() as connection:
                placeholders = ",".join("?" for _ in to_supersede)
                await connection.execute(
                    f"UPDATE events SET status = ?, updated_at = ? WHERE id IN ({placeholders})",
                    (EventStatus.SUPERSEDED.value, _now().isoformat(), *to_supersede),
                )
                await connection.commit()
        return len(to_supersede)

    async def published_with_closer_pending(
        self, home: GeoPoint, hubs: tuple[Hub, ...] = ()
    ) -> list[tuple[str, str]]:
        """Published events for which a strictly closer same-artist stop exists.

        A hub's own nearest stop is meant to be farther from home, so it is
        not a mistake worth flagging.
        """
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT * FROM events WHERE status IN "
                "('published', 'approved', 'pending_review', 'discovered')"
            )
            events = [_event_from_row(row) for row in await cursor.fetchall()]

        def distance(record: EventRecord) -> float | None:
            if record.venue_latitude is None or record.venue_longitude is None:
                return None
            return haversine_miles(
                home, GeoPoint(record.venue_latitude, record.venue_longitude)
            )

        by_artist: dict[str, list[EventRecord]] = {}
        for event in events:
            for reason in event.match_reasons:
                if reason.startswith("artist match: "):
                    key = normalize_text(reason[len("artist match: ") :])
                    if key:
                        by_artist.setdefault(key, []).append(event)
                    break
        flagged: list[tuple[str, str]] = []
        for siblings in by_artist.values():
            published = [e for e in siblings if e.status is EventStatus.PUBLISHED]
            others = [e for e in siblings if e.status is not EventStatus.PUBLISHED]
            for pub in published:
                pub_distance = distance(pub)
                if pub_distance is None or _nearest_for_a_hub(pub, siblings, hubs):
                    continue
                closer = [
                    (other_distance, other)
                    for other in others
                    if (other_distance := distance(other)) is not None
                    and other_distance < pub_distance - 1
                ]
                if closer:
                    flagged.append((pub.title, min(closer)[1].title))
        return flagged

    async def rejected_artist_signals(self) -> tuple[str, ...]:
        """Headliners of rejected events, mined as negative taste evidence.

        Only genre-matched rejections count: events rejected despite an
        "artist match" reason were logistics (tour duplicates, tributes,
        distance), not taste, and any artist with an approved or published
        event is exempt outright.
        """
        from music_event_bot.domain.scoring import _TRIBUTE_MARKERS

        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT * FROM events WHERE status IN "
                "('rejected', 'approved', 'published', 'publish_failed')"
            )
            events = [_event_from_row(row) for row in await cursor.fetchall()]

        def headliner(event: EventRecord) -> str:
            if event.artist:
                return normalize_text(event.artist)
            for name in event.artists:
                normalized = normalize_text(name)
                if normalized:
                    return normalized
            return ""

        liked: set[str] = set()
        for event in events:
            if event.status is not EventStatus.REJECTED:
                liked.update(
                    name
                    for name in (normalize_text(n) for n in (event.artist or "", *event.artists))
                    if name
                )
        demoted: dict[str, str] = {}
        for event in events:
            if event.status is not EventStatus.REJECTED:
                continue
            if any(reason.startswith("artist match:") for reason in event.match_reasons):
                continue
            title = normalize_text(event.title)
            if any(marker in title for marker in _TRIBUTE_MARKERS):
                continue
            name = headliner(event)
            if name and name not in liked and name not in demoted:
                demoted[name] = event.artist or event.artists[0]
        return tuple(sorted(demoted.values(), key=str.lower))

    async def review_queue_snapshot(
        self, limit: int
    ) -> tuple[int, int, list[EventRecord]]:
        """(queue size, cards already posted, next unposted events in post order)."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) AS n FROM events "
                "WHERE status IN ('pending_review', 'incomplete')"
            )
            row = await cursor.fetchone()
            total = int(row["n"]) if row else 0
            cursor = await connection.execute(
                """
                SELECT COUNT(*) AS n FROM events e JOIN reviews r ON r.event_id = e.id
                WHERE e.status IN ('pending_review', 'incomplete')
                  AND r.review_message_id IS NOT NULL
                """
            )
            row = await cursor.fetchone()
            posted = int(row["n"]) if row else 0
            cursor = await connection.execute(
                """
                SELECT e.* FROM events e LEFT JOIN reviews r ON r.event_id = e.id
                WHERE e.status IN ('pending_review', 'incomplete')
                  AND r.review_message_id IS NULL
                ORDER BY EXISTS(
                    SELECT 1 FROM event_sources s
                    WHERE s.event_id = e.id
                      AND s.source_name IN ('manual', 'request')
                ) DESC, e.score DESC, e.starts_at, e.id
                LIMIT ?
                """,
                (limit,),
            )
            events = [_event_from_row(row) for row in await cursor.fetchall()]
        return total, posted, events

    async def clear_review_message(self, event_id: str) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                "UPDATE reviews SET review_message_id = NULL, card_hash = NULL, "
                "updated_at = ? WHERE event_id = ?",
                (now, event_id),
            )
            await connection.commit()

    async def clear_review_messages(self, message_ids: set[int]) -> int:
        """Unregister cards whose Discord messages no longer exist.

        Their events repost on later sync cycles; without this, a manually
        deleted card's unchanged hash makes the sync skip it forever.
        """
        if not message_ids:
            return 0
        now = _now().isoformat()
        ids = sorted(message_ids)
        async with self.database.connect() as connection:
            placeholders = ",".join("?" for _ in ids)
            cursor = await connection.execute(
                f"UPDATE reviews SET review_message_id = NULL, card_hash = NULL, "
                f"updated_at = ? WHERE review_message_id IN ({placeholders})",
                (now, *ids),
            )
            await connection.commit()
            return cursor.rowcount

    async def list_events_needing_reminder(
        self, window_start: datetime, window_end: datetime
    ) -> list[tuple[EventRecord, list[int]]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.* FROM events e JOIN publications p ON p.event_id = e.id
                WHERE e.status = 'published' AND p.reminder_sent_at IS NULL
                  AND e.starts_at IS NOT NULL
                  AND datetime(e.starts_at) BETWEEN datetime(?) AND datetime(?)
                """,
                (
                    window_start.astimezone(UTC).isoformat(),
                    window_end.astimezone(UTC).isoformat(),
                ),
            )
            events = [_event_from_row(row) for row in await cursor.fetchall()]
            results: list[tuple[EventRecord, list[int]]] = []
            for event in events:
                cursor = await connection.execute(
                    "SELECT user_id FROM rsvps WHERE event_id = ? "
                    "AND state IN ('going', 'interested')",
                    (event.id,),
                )
                users = [int(row["user_id"]) for row in await cursor.fetchall()]
                results.append((event, users))
            return results

    async def mark_reminder_sent(self, event_id: str) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                "UPDATE publications SET reminder_sent_at = ? WHERE event_id = ?",
                (now, event_id),
            )
            await connection.commit()

    async def find_nearby_venue_events(
        self, event: EventRecord, hours: int = 6
    ) -> list[EventRecord]:
        """Other events at the same venue within a few hours — likely the
        same show listed twice (double listings, weekend vs day passes)."""
        if event.starts_at is None or not event.venue:
            return []
        iso = _iso(event.starts_at)
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT * FROM events
                WHERE venue_normalized = ? AND venue_normalized != '' AND id != ?
                  AND starts_at IS NOT NULL
                  AND datetime(starts_at) BETWEEN datetime(?, ?) AND datetime(?, ?)
                  AND status NOT IN ('rejected', 'expired')
                ORDER BY starts_at
                """,
                (
                    self._venue_key(event.venue),
                    event.id,
                    iso,
                    f"-{hours} hours",
                    iso,
                    f"+{hours} hours",
                ),
            )
            return [_event_from_row(row) for row in await cursor.fetchall()]

    async def list_departed_events_with_cards(self) -> list[EventRecord]:
        """Events that left the review queue but still have a posted card.

        Their cards need one final render (expired/rejected/published state,
        buttons removed); afterwards the card hash makes them free to check.
        """
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.* FROM events e JOIN reviews r ON r.event_id = e.id
                WHERE r.review_message_id IS NOT NULL
                  AND e.status NOT IN ('pending_review', 'incomplete', 'publish_failed')
                """
            )
            return [_event_from_row(row) for row in await cursor.fetchall()]

    async def list_registered_review_message_ids(self) -> frozenset[int]:
        """Message IDs of every canonical review card, regardless of status."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT review_message_id FROM reviews WHERE review_message_id IS NOT NULL"
            )
            return frozenset(int(row["review_message_id"]) for row in await cursor.fetchall())

    async def list_review_registrations(self) -> list[tuple[str, int, int]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT r.event_id, r.review_channel_id, r.review_message_id
                FROM reviews r JOIN events e ON e.id = r.event_id
                WHERE r.review_message_id IS NOT NULL
                  AND e.status IN ('pending_review', 'incomplete', 'publish_failed')
                """
            )
            return [
                (row["event_id"], int(row["review_channel_id"]), int(row["review_message_id"]))
                for row in await cursor.fetchall()
            ]

    async def get_review_message_id(self, event_id: str) -> int | None:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT review_message_id FROM reviews WHERE event_id = ?", (event_id,)
            )
            row = await cursor.fetchone()
            return int(row["review_message_id"]) if row and row["review_message_id"] else None

    async def upsert_rsvp(
        self, event_id: str, user_id: int, display_name: str, state: str
    ) -> None:
        if state not in ("going", "interested", "declined"):
            raise ValueError(f"Unknown RSVP state: {state}")
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO rsvps(event_id, user_id, display_name, state, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    state = excluded.state,
                    updated_at = excluded.updated_at
                """,
                (event_id, str(user_id), display_name, state, now),
            )
            await connection.commit()

    async def get_rsvps(self, event_id: str) -> dict[str, list[str]]:
        """Display names grouped by RSVP state, earliest responders first."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT display_name, state FROM rsvps WHERE event_id = ? ORDER BY updated_at",
                (event_id,),
            )
            groups: dict[str, list[str]] = {}
            for row in await cursor.fetchall():
                groups.setdefault(row["state"], []).append(row["display_name"])
            return groups

    async def list_announcement_registrations(self) -> list[tuple[str, int]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT p.event_id, p.announcement_message_id
                FROM publications p JOIN events e ON e.id = p.event_id
                WHERE p.announcement_message_id IS NOT NULL AND e.status = 'published'
                UNION ALL
                SELECT c.event_id, c.message_id
                FROM announcement_copies c JOIN events e ON e.id = c.event_id
                WHERE e.status = 'published'
                """
            )
            return [
                (row["event_id"], int(row["announcement_message_id"]))
                for row in await cursor.fetchall()
            ]

    async def count_publications_since(self, cutoff: datetime) -> int:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) AS count FROM publications "
                "WHERE state = 'published' AND updated_at >= ?",
                (cutoff.astimezone(UTC).isoformat(),),
            )
            row = await cursor.fetchone()
            return int(row["count"]) if row else 0

    async def get_review_sync_state(self, event_id: str) -> tuple[int | None, str | None]:
        """Return the posted review message ID and the card hash it carries."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT review_message_id, card_hash FROM reviews WHERE event_id = ?",
                (event_id,),
            )
            row = await cursor.fetchone()
            if row is None or not row["review_message_id"]:
                return None, None
            return int(row["review_message_id"]), row["card_hash"]

    async def set_review_message(
        self,
        event_id: str,
        channel_id: int,
        message_id: int,
        card_hash: str | None = None,
    ) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO reviews(
                    event_id, review_channel_id, review_message_id, notified_at,
                    card_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    review_channel_id = excluded.review_channel_id,
                    review_message_id = excluded.review_message_id,
                    notified_at = COALESCE(reviews.notified_at, excluded.notified_at),
                    card_hash = excluded.card_hash,
                    updated_at = excluded.updated_at
                """,
                (event_id, str(channel_id), str(message_id), now, card_hash, now),
            )
            await connection.commit()

    async def update_event(self, event_id: str, **fields: Any) -> EventRecord:
        allowed = {
            "title",
            "artist",
            "venue",
            "location",
            "starts_at",
            "ends_at",
            "timezone",
            "url",
            "image_url",
            "description",
            "genres",
        }
        invalid = set(fields) - allowed
        if invalid:
            raise ValueError(f"Unsupported event fields: {', '.join(sorted(invalid))}")

        values: dict[str, Any] = {}
        for key, value in fields.items():
            if key in {"starts_at", "ends_at"}:
                if value is not None and not isinstance(value, datetime):
                    raise TypeError(f"{key} must be datetime or None")
                values[key] = _iso(value)
            elif key == "genres":
                values["genres_json"] = json.dumps(normalize_genres(tuple(value)))
            elif key in {"url", "image_url"}:
                values[key] = normalize_url(value)
            else:
                values[key] = value
        if "title" in values:
            values["title_normalized"] = normalize_text(values["title"])
        if "venue" in values:
            values["venue_normalized"] = self._venue_key(values["venue"])
        values["updated_at"] = _now().isoformat()

        assignments = ", ".join(f"{key} = ?" for key in values)
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                f"UPDATE events SET {assignments} WHERE id = ?",
                (*values.values(), event_id),
            )
            if cursor.rowcount != 1:
                await connection.rollback()
                raise KeyError(f"Unknown event ID: {event_id}")
            cursor = await connection.execute("SELECT * FROM events WHERE id = ?", (event_id,))
            row = await cursor.fetchone()
            if row is None:
                await connection.rollback()
                raise KeyError(f"Unknown event ID: {event_id}")
            record = _event_from_row(row)
            if record.status == EventStatus.INCOMPLETE and record.is_complete:
                await connection.execute(
                    "UPDATE events SET status = ? WHERE id = ?",
                    (EventStatus.PENDING_REVIEW.value, event_id),
                )
            if values.keys() & {"title", "venue", "starts_at"}:
                await self._resync_fingerprint(connection, event_id)
            await connection.commit()
        updated = await self.get_event(event_id)
        if updated is None:
            raise RuntimeError("Updated event disappeared")
        return updated

    async def approve(self, event_id: str, reviewer_id: int) -> EventRecord:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute("SELECT * FROM events WHERE id = ?", (event_id,))
            row = await cursor.fetchone()
            if row is None:
                await connection.rollback()
                raise KeyError(f"Unknown event ID: {event_id}")
            event = _event_from_row(row)
            if not event.is_complete:
                await connection.rollback()
                raise ValueError(
                    "Event needs a title, venue, location, and start time before approval"
                )
            if event.status not in {
                EventStatus.PENDING_REVIEW,
                EventStatus.APPROVED,
                EventStatus.PUBLISH_FAILED,
                EventStatus.PUBLISHED,
            }:
                await connection.rollback()
                raise ValueError(f"Event cannot be approved from state {event.status}")
            if event.status != EventStatus.PUBLISHED:
                await connection.execute(
                    "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                    (EventStatus.APPROVED.value, now, event_id),
                )
            await connection.execute(
                """
                UPDATE reviews SET decision = 'approved', reviewer_id = ?,
                    decided_at = ?, updated_at = ? WHERE event_id = ?
                """,
                (str(reviewer_id), now, now, event_id),
            )
            await connection.commit()
        approved = await self.get_event(event_id)
        if approved is None:
            raise RuntimeError("Approved event disappeared")
        return approved

    async def reject(self, event_id: str, reviewer_id: int, reason: str | None = None) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                UPDATE events SET status = ?, updated_at = ?
                WHERE id = ? AND status IN ('pending_review', 'incomplete', 'publish_failed')
                """,
                (EventStatus.REJECTED.value, now, event_id),
            )
            if cursor.rowcount != 1:
                await connection.rollback()
                raise ValueError("Event does not exist or cannot be rejected in its current state")
            await connection.execute(
                """
                UPDATE reviews SET decision = 'rejected', reviewer_id = ?, reason = ?,
                    decided_at = ?, updated_at = ? WHERE event_id = ?
                """,
                (str(reviewer_id), reason, now, now, event_id),
            )
            await connection.commit()

    async def retract(self, event_id: str, reviewer_id: int, reason: str | None = None) -> None:
        """Reject an event that already reached approved or published.

        reject() deliberately refuses these states, because a published event
        has a live announcement and a scheduled event that a status flip does
        not touch. But the decision to stop featuring a show can arrive after
        it went out -- most obviously when an act is added to the blocklist
        later -- and until now there was no way to record that at all.

        This only moves the row and the review decision. It does NOT delete the
        Discord announcement, the scheduled event, or any calendar entry written
        from it; those are external and have to come down separately. The
        publication row is left intact so the announcement it points at stays
        traceable.
        """
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                UPDATE events SET status = ?, updated_at = ?
                WHERE id = ? AND status IN ('approved', 'published')
                """,
                (EventStatus.REJECTED.value, now, event_id),
            )
            if cursor.rowcount != 1:
                await connection.rollback()
                raise ValueError(
                    "Event does not exist or is not approved/published; "
                    "use reject() for events still in review"
                )
            await connection.execute(
                """
                INSERT INTO reviews(event_id, decision, reviewer_id, reason,
                                    decided_at, updated_at)
                VALUES(?, 'rejected', ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    decision = 'rejected', reviewer_id = excluded.reviewer_id,
                    reason = excluded.reason, decided_at = excluded.decided_at,
                    updated_at = excluded.updated_at
                """,
                (event_id, str(reviewer_id), reason, now, now),
            )
            await connection.commit()

    async def begin_publication(self, event_id: str) -> dict[str, Any]:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute("SELECT status FROM events WHERE id = ?", (event_id,))
            row = await cursor.fetchone()
            if row is None:
                await connection.rollback()
                raise KeyError(f"Unknown event ID: {event_id}")
            if row["status"] not in {
                EventStatus.APPROVED.value,
                EventStatus.PUBLISH_FAILED.value,
                EventStatus.PUBLISHED.value,
            }:
                await connection.rollback()
                raise ValueError(f"Event is not approved for publication: {row['status']}")
            await connection.execute(
                """
                INSERT INTO publications(event_id, state, attempts, updated_at)
                VALUES (?, 'publishing', 1, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    state = 'publishing', attempts = publications.attempts + 1,
                    last_error = NULL, updated_at = excluded.updated_at
                """,
                (event_id, now),
            )
            cursor = await connection.execute(
                "SELECT * FROM publications WHERE event_id = ?", (event_id,)
            )
            publication = dict(await cursor.fetchone())
            await connection.commit()
            return publication

    async def record_scheduled_event(self, event_id: str, scheduled_event_id: int) -> None:
        await self._update_publication(
            event_id, scheduled_event_id=str(scheduled_event_id), state="scheduled_event_created"
        )

    async def record_announcement(
        self, event_id: str, message_id: int, channel_id: int | None = None
    ) -> None:
        # The channel is stored because announcements are re-found by scanning
        # one channel's history for the event marker. Once regional shows go
        # to their own channel, a crash mid-publish would otherwise rescan the
        # wrong one and post the event a second time.
        values = {
            "announcement_message_id": str(message_id),
            "state": "announcement_created",
        }
        if channel_id is not None:
            values["announcement_channel_id"] = str(channel_id)
        await self._update_publication(event_id, **values)

    async def record_announcement_copy(
        self, event_id: str, channel_id: int, message_id: int
    ) -> None:
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO announcement_copies(event_id, channel_id, message_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_id, channel_id) DO UPDATE SET
                    message_id = excluded.message_id
                """,
                (event_id, str(channel_id), str(message_id), _now().isoformat()),
            )
            await connection.commit()

    async def list_announcement_copies(self, event_id: str) -> tuple[tuple[int, int], ...]:
        """(channel, message) of every silent copy of an event's announcement."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT channel_id, message_id FROM announcement_copies
                WHERE event_id = ? ORDER BY channel_id
                """,
                (event_id,),
            )
            return tuple(
                (int(row["channel_id"]), int(row["message_id"]))
                for row in await cursor.fetchall()
            )

    async def mark_published(self, event_id: str) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                SELECT scheduled_event_id, announcement_message_id
                FROM publications WHERE event_id = ?
                """,
                (event_id,),
            )
            row = await cursor.fetchone()
            # The announcement is required; the Scheduled Event is optional
            # (the guild may be at Discord's pending-event cap).
            if row is None or not row["announcement_message_id"]:
                await connection.rollback()
                raise ValueError("Publication is missing its announcement")
            await connection.execute(
                "UPDATE publications SET state = 'published', updated_at = ? WHERE event_id = ?",
                (now, event_id),
            )
            await connection.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (EventStatus.PUBLISHED.value, now, event_id),
            )
            await connection.commit()

    async def mark_publish_failed(self, event_id: str, error: str) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO publications(event_id, state, attempts, last_error, updated_at)
                VALUES (?, 'failed', 1, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    state = 'failed', last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (event_id, error[:2000], now),
            )
            await connection.execute(
                "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                (EventStatus.PUBLISH_FAILED.value, now, event_id),
            )
            await connection.commit()

    async def _update_publication(self, event_id: str, **values: str) -> None:
        values["updated_at"] = _now().isoformat()
        assignments = ", ".join(f"{key} = ?" for key in values)
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                f"UPDATE publications SET {assignments} WHERE event_id = ?",
                (*values.values(), event_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Publication not initialized for event {event_id}")
            await connection.commit()

    async def get_publication(self, event_id: str) -> dict[str, Any] | None:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT * FROM publications WHERE event_id = ?", (event_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def set_genre_role(self, genre: str, role_id: int) -> None:
        normalized = normalize_text(genre)
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO genre_roles(genre, role_id, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(genre) DO UPDATE SET role_id = excluded.role_id,
                    updated_at = excluded.updated_at
                """,
                (normalized, str(role_id), now),
            )
            await connection.commit()

    async def seed_genre_roles(self, mappings: dict[str, int]) -> None:
        for genre, role_id in mappings.items():
            await self.set_genre_role(genre, role_id)

    async def seed_genre_role_aliases(self, role_map: dict[str, int]) -> int:
        """Alias mapped genre tags onto bucket roles for announcement pings.

        Every cached tag mapping that points at exactly one Discord bucket
        becomes a genre_roles row (e.g. "dance electronic" -> the EDM role),
        so Ticketmaster genre names resolve to roles the way bucket names do.
        Explicit rows — settings seeds and /event set-role — are never
        overwritten, and ambiguous multi-bucket tags are skipped.
        """
        if not role_map:
            return 0
        now = _now().isoformat()
        added = 0
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT tag, buckets_json FROM genre_tag_map")
            rows = await cursor.fetchall()
            for row in rows:
                buckets = json.loads(row["buckets_json"])
                if len(buckets) != 1:
                    continue
                role_id = role_map.get(str(buckets[0]))
                if role_id is None:
                    continue
                genre_key = normalize_text(row["tag"])
                if not genre_key:
                    continue
                insert_cursor = await connection.execute(
                    """
                    INSERT INTO genre_roles(genre, role_id, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(genre) DO NOTHING
                    """,
                    (genre_key, str(role_id), now),
                )
                added += insert_cursor.rowcount
            await connection.commit()
        return added

    async def get_roles_for_genres(self, genres: tuple[str, ...]) -> tuple[int, ...]:
        """Return every role the event's genres point at, best match first.

        Events carry several genres, so a crossover bill can legitimately
        belong to more than one community role. Distinct roles are ordered by
        how many genres voted for them; ties go to the earliest-listed genre.
        """
        normalized = [normalize_text(genre) for genre in genres]
        if not normalized:
            return ()
        votes: dict[int, list[int]] = {}
        async with self.database.connect() as connection:
            for position, genre in enumerate(normalized):
                cursor = await connection.execute(
                    "SELECT role_id FROM genre_roles WHERE genre = ?", (genre,)
                )
                row = await cursor.fetchone()
                if row:
                    role_id = int(row["role_id"])
                    entry = votes.setdefault(role_id, [0, position])
                    entry[0] += 1
        ranked = sorted(votes.items(), key=lambda item: (-item[1][0], item[1][1]))
        return tuple(role_id for role_id, _ in ranked)

    async def count_pings_since(self, user_id: int, cutoff: datetime) -> int:
        """How much of a member's daily budget is already spent."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) AS count FROM user_notifications "
                "WHERE user_id = ? AND state = 'pinged' AND matched_at >= ?",
                (str(user_id), cutoff.astimezone(UTC).isoformat()),
            )
            row = await cursor.fetchone()
            return int(row["count"]) if row else 0

    async def record_notifications(self, event_id: str, states: dict[int, str]) -> None:
        """Record who an event was mentioned to, and who it was queued for."""
        if not states:
            return
        now = _now().isoformat()
        async with self.database.connect() as connection:
            for user_id, state in states.items():
                await connection.execute(
                    """
                    INSERT INTO user_notifications(event_id, user_id, state, matched_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(event_id, user_id) DO NOTHING
                    """,
                    (event_id, str(user_id), state, now),
                )
            await connection.commit()

    async def get_pinged_users(self, event_id: str) -> tuple[int, ...]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT user_id FROM user_notifications "
                "WHERE event_id = ? AND state = 'pinged' ORDER BY user_id",
                (event_id,),
            )
            return tuple(int(row["user_id"]) for row in await cursor.fetchall())

    async def expire_stale_queued(self, now: datetime) -> int:
        """Drop queued items whose show has already started.

        A catch-up post pointing at a gig that began last night is worse than
        silence, and leaving them queued is what turns the backlog into a
        lag machine.
        """
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                UPDATE user_notifications SET state = 'expired'
                WHERE state = 'queued' AND event_id IN (
                    SELECT id FROM events
                    WHERE starts_at IS NOT NULL AND datetime(starts_at) <= datetime(?)
                )
                """,
                (now.astimezone(UTC).isoformat(),),
            )
            await connection.commit()
            return cursor.rowcount or 0

    async def list_queued_notifications(self) -> list[tuple[EventRecord, list[int]]]:
        """Queued overflow, soonest show first."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.* FROM events e
                WHERE e.id IN (SELECT event_id FROM user_notifications WHERE state = 'queued')
                ORDER BY e.starts_at IS NULL, e.starts_at
                """
            )
            events = [_event_from_row(row) for row in await cursor.fetchall()]
            results: list[tuple[EventRecord, list[int]]] = []
            for event in events:
                cursor = await connection.execute(
                    "SELECT user_id FROM user_notifications "
                    "WHERE event_id = ? AND state = 'queued'",
                    (event.id,),
                )
                results.append(
                    (event, [int(row["user_id"]) for row in await cursor.fetchall()])
                )
            return results

    async def mark_notifications_delivered(self, event_ids: tuple[str, ...]) -> None:
        if not event_ids:
            return
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                f"""
                UPDATE user_notifications SET state = 'delivered', delivered_at = ?
                WHERE state = 'queued' AND event_id IN ({",".join("?" for _ in event_ids)})
                """,
                (now, *event_ids),
            )
            await connection.commit()

    async def list_announced_events(
        self, since: datetime
    ) -> list[tuple[EventRecord, datetime]]:
        """Published events paired with when their announcement went out.

        publications.updated_at is when mark_published last touched the row,
        which for a published event is the announcement. Good enough to
        replay the day's sequence, which is all the cap needs.
        """
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.*, p.updated_at AS announced_at
                FROM events e JOIN publications p ON p.event_id = e.id
                WHERE p.state = 'published' AND p.updated_at >= ?
                ORDER BY p.updated_at
                """,
                (since.astimezone(UTC).isoformat(),),
            )
            results: list[tuple[EventRecord, datetime]] = []
            for row in await cursor.fetchall():
                announced = _parse_datetime(row["announced_at"])
                if announced is not None:
                    results.append((_event_from_row(row), announced))
            return results

    async def list_genre_roles(self) -> dict[str, int]:
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT genre, role_id FROM genre_roles")
            return {str(row["genre"]): int(row["role_id"]) for row in await cursor.fetchall()}

    async def list_user_profiles(self) -> dict[int, dict[str, Any]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT * FROM user_profiles")
            return {int(row["user_id"]): dict(row) for row in await cursor.fetchall()}

    async def get_user_profile(self, user_id: int) -> dict[str, Any] | None:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT * FROM user_profiles WHERE user_id = ?", (str(user_id),)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_user_profile(self, user_id: int, **fields: Any) -> None:
        """Apply a member's own change to their profile.

        Stamps customized_at, which is what stops a later seed run handing
        back the settings they just changed.
        """
        allowed = {"metro", "travel_band", "daily_ping_cap", "delivery", "display_name"}
        invalid = set(fields) - allowed
        if invalid:
            raise ValueError(f"Unsupported profile fields: {', '.join(sorted(invalid))}")
        now = _now().isoformat()
        values = {**fields, "customized_at": now, "updated_at": now}
        assignments = ", ".join(f"{key} = ?" for key in values)
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                f"UPDATE user_profiles SET {assignments} WHERE user_id = ?",
                (*values.values(), str(user_id)),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"No profile for user {user_id}")
            await connection.commit()

    async def set_user_taste(self, user_id: int, kind: str, value: str, weight: int) -> None:
        """Set one taste row outright, weight included.

        Unlike add_user_taste this overwrites, because it is how a member
        drops a genre: weight goes negative, which reads as "stop showing me
        this" and survives a reseed.
        """
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO user_taste(user_id, kind, value, weight, source, updated_at)
                VALUES (?, ?, ?, ?, 'self', ?)
                ON CONFLICT(user_id, kind, value) DO UPDATE SET
                    weight = excluded.weight, source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (str(user_id), kind, value, weight, now),
            )
            await connection.commit()

    async def get_user_taste(self, user_id: int, kind: str) -> dict[str, int]:
        """One member's values for a kind, weights included so the profile
        card can show what they have dropped as well as what they hold."""
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT value, weight FROM user_taste WHERE user_id = ? AND kind = ? "
                "ORDER BY value",
                (str(user_id), kind),
            )
            return {str(row["value"]): int(row["weight"]) for row in await cursor.fetchall()}

    async def list_user_taste(self, kind: str) -> dict[int, set[str]]:
        """Every member's values for one taste kind, positive weights only.

        A negative weight is "stop showing me this", so it must not read back
        as evidence the member already holds that genre.
        """
        grouped: dict[int, set[str]] = {}
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT user_id, value FROM user_taste WHERE kind = ? AND weight > 0", (kind,)
            )
            for row in await cursor.fetchall():
                grouped.setdefault(int(row["user_id"]), set()).add(str(row["value"]))
        return grouped

    async def followed_genres(
        self, buckets: frozenset[str]
    ) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Specific genres members follow, each with its followers' names.

        They share the "genre" taste rows with the role buckets (the table's
        CHECK constraint allows no other kind); anything that is not a bucket
        is a genre the member followed by name. Only members who still take
        alerts count: someone who switched delivery off should not be pulling
        shows into the review queue.
        """
        followers: dict[str, set[str]] = {}
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT t.value, COALESCE(p.display_name, t.user_id) AS name
                FROM user_taste t JOIN user_profiles p ON p.user_id = t.user_id
                WHERE t.kind = 'genre' AND t.weight > 0 AND p.delivery != 'off'
                """
            )
            for row in await cursor.fetchall():
                if str(row["value"]) in buckets:
                    continue
                followers.setdefault(str(row["value"]), set()).add(str(row["name"]))
        return tuple(
            (genre, tuple(sorted(names, key=str.casefold)))
            for genre, names in sorted(followers.items())
        )

    async def list_user_taste_weighted(self, kind: str) -> dict[int, dict[str, int]]:
        """Every member's values for one kind, weights included.

        Unlike list_user_taste this keeps the negatives: a demoted act is
        evidence too, it just points the other way.
        """
        grouped: dict[int, dict[str, int]] = {}
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT user_id, value, weight FROM user_taste WHERE kind = ?", (kind,)
            )
            for row in await cursor.fetchall():
                grouped.setdefault(int(row["user_id"]), {})[str(row["value"])] = int(
                    row["weight"]
                )
        return grouped

    async def upsert_user_profile(
        self,
        user_id: int,
        *,
        display_name: str,
        metro: str,
        travel_band: str,
        daily_ping_cap: int,
        source: str,
    ) -> None:
        """Create or refresh a profile, never clobbering hand-tuned settings.

        Only display_name is refreshed on conflict: metro, travel band and cap
        are the member's to set, and a re-run of the seed must not reset them.
        """
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO user_profiles(
                    user_id, display_name, metro, travel_band, daily_ping_cap,
                    source, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    updated_at = excluded.updated_at
                """,
                (
                    str(user_id),
                    display_name,
                    metro,
                    travel_band,
                    daily_ping_cap,
                    source,
                    now,
                    now,
                ),
            )
            await connection.commit()

    async def add_user_taste(
        self, user_id: int, kind: str, values: tuple[str, ...], *, source: str, weight: int = 1
    ) -> int:
        """Add taste rows for a member; rows that already exist are left alone.

        Deliberately does not update on conflict: a member who demoted a genre
        to a negative weight must not have the seed promote it back.
        """
        if not values:
            return 0
        now = _now().isoformat()
        added = 0
        async with self.database.connect() as connection:
            for value in values:
                cursor = await connection.execute(
                    """
                    INSERT INTO user_taste(user_id, kind, value, weight, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, kind, value) DO NOTHING
                    """,
                    (str(user_id), kind, value, weight, source, now),
                )
                added += cursor.rowcount or 0
            await connection.commit()
        return added

    async def known_genres(self) -> tuple[str, ...]:
        """Every genre that resolves to a community role.

        This is the curated vocabulary the genre classifier is allowed to
        assign: a label outside it maps to no role, so guessing one would leave
        the event in the catch-all anyway.
        """
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT genre FROM genre_roles ORDER BY genre")
            return tuple(str(row["genre"]) for row in await cursor.fetchall())

    async def store_taste_preferences(self, kind: str, values: set[str], source: str) -> None:
        """Merge preference values for a kind/source; existing rows persist."""
        now = _now().isoformat()
        async with self.database.connect() as connection:
            for value in values:
                await connection.execute(
                    """
                    INSERT INTO taste_preferences(kind, value, source, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(kind, value, source) DO UPDATE SET
                        updated_at = excluded.updated_at
                    """,
                    (kind, value, source, now),
                )
            await connection.commit()

    async def get_taste_preferences(self, kind: str, source: str) -> tuple[str, ...]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT value FROM taste_preferences WHERE kind = ? AND source = ?",
                (kind, source),
            )
            return tuple(sorted(row["value"] for row in await cursor.fetchall()))

    async def latest_taste_preference_update(self, source: str) -> datetime | None:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT MAX(updated_at) AS latest FROM taste_preferences WHERE source = ?",
                (source,),
            )
            row = await cursor.fetchone()
            if row is None or row["latest"] is None:
                return None
            return datetime.fromisoformat(row["latest"])

    async def get_artist_tag_freshness(
        self, source: str = "lastfm"
    ) -> dict[str, tuple[datetime, int]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT artist_normalized, fetched_at, tag_count
                FROM artist_tag_fetches WHERE source = ?
                """,
                (source,),
            )
            return {
                row["artist_normalized"]: (
                    datetime.fromisoformat(row["fetched_at"]),
                    int(row["tag_count"]),
                )
                for row in await cursor.fetchall()
            }

    async def store_artist_tags(
        self,
        artist_normalized: str,
        tags: list[tuple[str, int]],
        source: str = "lastfm",
    ) -> None:
        """Merge newly observed tags into the artist's stored set.

        Tags accumulate across fetches so an artist's history is never
        forgotten when their community tags evolve; only weights update.
        """
        now = _now().isoformat()
        async with self.database.connect() as connection:
            for tag, weight in tags:
                await connection.execute(
                    """
                    INSERT INTO artist_tags(artist_normalized, tag, weight, source, fetched_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(artist_normalized, tag, source) DO UPDATE SET
                        weight = excluded.weight,
                        fetched_at = excluded.fetched_at
                    """,
                    (artist_normalized, tag, weight, source, now),
                )
            cursor = await connection.execute(
                "SELECT COUNT(*) AS count FROM artist_tags "
                "WHERE artist_normalized = ? AND source = ?",
                (artist_normalized, source),
            )
            row = await cursor.fetchone()
            total_tags = int(row["count"]) if row else 0
            await connection.execute(
                """
                INSERT INTO artist_tag_fetches(artist_normalized, source, fetched_at, tag_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(artist_normalized, source) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    tag_count = excluded.tag_count
                """,
                (artist_normalized, source, now, total_tags),
            )
            await connection.commit()

    async def get_tags_for_artists(
        self, artists_normalized: set[str], source: str | None = None
    ) -> set[str]:
        async with self.database.connect() as connection:
            if source is None:
                cursor = await connection.execute(
                    "SELECT artist_normalized, tag FROM artist_tags"
                )
            else:
                cursor = await connection.execute(
                    "SELECT artist_normalized, tag FROM artist_tags WHERE source = ?",
                    (source,),
                )
            return {
                row["tag"]
                for row in await cursor.fetchall()
                if row["artist_normalized"] in artists_normalized
            }

    async def get_tag_mappings(
        self, tags: set[str]
    ) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                "SELECT tag, buckets_json, broad_genres_json FROM genre_tag_map"
            )
            return {
                row["tag"]: (
                    tuple(json.loads(row["buckets_json"])),
                    tuple(json.loads(row["broad_genres_json"])),
                )
                for row in await cursor.fetchall()
                if row["tag"] in tags
            }

    async def store_tag_mappings(
        self,
        mappings: dict[str, tuple[tuple[str, ...], tuple[str, ...]]],
        model: str,
    ) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            for tag, (buckets, broad_genres) in mappings.items():
                await connection.execute(
                    """
                    INSERT INTO genre_tag_map(
                        tag, buckets_json, broad_genres_json, model, mapped_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tag) DO UPDATE SET
                        buckets_json = excluded.buckets_json,
                        broad_genres_json = excluded.broad_genres_json,
                        model = excluded.model,
                        mapped_at = excluded.mapped_at
                    """,
                    (
                        tag,
                        json.dumps(sorted(buckets)),
                        json.dumps(sorted(broad_genres)),
                        model,
                        now,
                    ),
                )
            await connection.commit()

    async def backfill_ticketmaster_coordinates(self) -> int:
        updated = 0
        now = _now().isoformat()
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.id, s.raw_json
                FROM events e
                JOIN event_sources s ON s.event_id = e.id
                WHERE s.source_name = 'ticketmaster'
                  AND (e.venue_latitude IS NULL OR e.venue_longitude IS NULL)
                """
            )
            for row in await cursor.fetchall():
                try:
                    raw = json.loads(row["raw_json"])
                except (TypeError, json.JSONDecodeError):
                    continue
                coordinates = _coordinates_from_ticketmaster_raw(raw)
                if coordinates is None:
                    continue
                result = await connection.execute(
                    """
                    UPDATE events
                    SET venue_latitude = ?, venue_longitude = ?, updated_at = ?
                    WHERE id = ?
                      AND (venue_latitude IS NULL OR venue_longitude IS NULL)
                    """,
                    (
                        coordinates.latitude,
                        coordinates.longitude,
                        now,
                        row["id"],
                    ),
                )
                updated += result.rowcount
            await connection.commit()
        return updated

    async def backfill_venue_coordinates(self) -> int:
        """Lend coordless events the coordinates of another event at the same room.

        Only Ticketmaster supplies coordinates, so every show the curator
        calendar or a venue feed adds arrives without them -- and the channel
        split treats a coordless venue as local. That sent Skully's (Columbus,
        168 miles out) to the main channel with role pings, though the same
        room's Ticketmaster rows had sat in this table with coordinates all
        along. Borrowing needs the same normalized venue AND addresses that
        agree on the town, because venue names repeat across cities.
        """
        updated = 0
        now = _now().isoformat()
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT venue_normalized, location, venue_latitude, venue_longitude
                FROM events
                WHERE venue_latitude IS NOT NULL AND venue_longitude IS NOT NULL
                  AND venue_normalized IS NOT NULL AND venue_normalized != ''
                ORDER BY updated_at DESC
                """
            )
            donors: dict[str, list[tuple[str | None, float, float]]] = {}
            for row in await cursor.fetchall():
                donors.setdefault(str(row["venue_normalized"]), []).append(
                    (row["location"], float(row["venue_latitude"]), float(row["venue_longitude"]))
                )
            if not donors:
                return 0
            cursor = await connection.execute(
                """
                SELECT id, venue_normalized, location FROM events
                WHERE (venue_latitude IS NULL OR venue_longitude IS NULL)
                  AND venue_normalized IS NOT NULL AND venue_normalized != ''
                """
            )
            for row in await cursor.fetchall():
                match = next(
                    (
                        (latitude, longitude)
                        for location, latitude, longitude in donors.get(
                            str(row["venue_normalized"]), []
                        )
                        if same_locality(row["location"], location)
                    ),
                    None,
                )
                if match is None:
                    continue
                result = await connection.execute(
                    """
                    UPDATE events
                    SET venue_latitude = ?, venue_longitude = ?, updated_at = ?
                    WHERE id = ?
                      AND (venue_latitude IS NULL OR venue_longitude IS NULL)
                    """,
                    (match[0], match[1], now, row["id"]),
                )
                updated += result.rowcount
            await connection.commit()
        return updated

    async def apply_venue_coordinates(self, coordinates: VenueCoordinates) -> int:
        """Repair stored pins without changing approval or publication history."""
        if not coordinates.entries:
            return 0
        updated = 0
        async with self.database.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                "SELECT id, venue, location, venue_latitude, venue_longitude FROM events"
            )
            for row in await cursor.fetchall():
                pin = coordinates.resolve(row["venue"], row["location"])
                if pin is None or (row["venue_latitude"], row["venue_longitude"]) == (
                    pin.latitude, pin.longitude
                ):
                    continue
                await connection.execute(
                    "UPDATE events SET venue_latitude = ?, venue_longitude = ?, "
                    "updated_at = ? WHERE id = ?",
                    (pin.latitude, pin.longitude, _now().isoformat(), row["id"]),
                )
                updated += 1
            await connection.commit()
        return updated

    async def rescore_reviewable_events(
        self,
        profile: TasteProfile,
        home: GeoPoint,
        max_travel_radius_miles: int,
    ) -> int:
        statuses = (
            EventStatus.PENDING_REVIEW.value,
            EventStatus.INCOMPLETE.value,
            EventStatus.PUBLISH_FAILED.value,
        )
        now = _now().isoformat()
        updated = 0
        async with self.database.connect() as connection:
            placeholders = ",".join("?" for _ in statuses)
            cursor = await connection.execute(
                f"SELECT * FROM events WHERE status IN ({placeholders})", statuses
            )
            for row in await cursor.fetchall():
                event = _event_from_row(row)
                score = score_event(
                    event,
                    profile,
                    home=home,
                    max_travel_radius_miles=max_travel_radius_miles,
                )
                result = await connection.execute(
                    """
                    UPDATE events
                    SET score = ?, match_reasons_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (score.score, json.dumps(score.reasons), now, event.id),
                )
                updated += result.rowcount
            await connection.commit()
        return updated

    async def record_job_run(
        self,
        job_name: str,
        started_at: datetime,
        status: str,
        details: dict[str, Any],
    ) -> None:
        now = _now().isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """
                INSERT INTO job_runs(job_name, started_at, finished_at, status, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    job_name,
                    started_at.astimezone(UTC).isoformat(),
                    now,
                    status,
                    json.dumps(details, sort_keys=True, default=str),
                ),
            )
            await connection.commit()

    async def expire_past_events(self, grace: timedelta = timedelta(hours=12)) -> int:
        cutoff = (_now() - grace).isoformat()
        async with self.database.connect() as connection:
            cursor = await connection.execute(
                """
                UPDATE events SET status = ?, updated_at = ?
                WHERE starts_at < ?
                  AND status IN ('discovered', 'pending_review', 'incomplete', 'approved')
                """,
                (EventStatus.EXPIRED.value, _now().isoformat(), cutoff),
            )
            await connection.commit()
            return cursor.rowcount

    async def health(self) -> dict[str, Any]:
        async with self.database.connect() as connection:
            cursor = await connection.execute("SELECT COUNT(*) AS count FROM events")
            event_count = int((await cursor.fetchone())["count"])
            cursor = await connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            )
            schema_version = int((await cursor.fetchone())["version"])
            cursor = await connection.execute(
                """
                SELECT job_name, status, finished_at FROM job_runs
                WHERE id IN (SELECT MAX(id) FROM job_runs GROUP BY job_name)
                """
            )
            jobs = [dict(row) for row in await cursor.fetchall()]
            cursor = await connection.execute(
                "SELECT COUNT(*) AS count FROM artist_tag_fetches"
            )
            tagged_artist_count = int((await cursor.fetchone())["count"])
            cursor = await connection.execute("SELECT COUNT(*) AS count FROM genre_tag_map")
            mapped_tag_count = int((await cursor.fetchone())["count"])
            return {
                "database": str(self.database.path),
                "schema_version": schema_version,
                "event_count": event_count,
                "latest_jobs": jobs,
                "tagged_artist_count": tagged_artist_count,
                "mapped_tag_count": mapped_tag_count,
            }
