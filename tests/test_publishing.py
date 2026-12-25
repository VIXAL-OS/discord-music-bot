from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from music_event_bot.domain.blocklist import Blocklist
from music_event_bot.domain.geography import GeoPoint
from music_event_bot.domain.metros import Hub, metro
from music_event_bot.domain.models import EventRecord, EventStatus, ScoreResult
from music_event_bot.services.publishing import PublicationService

_EASTERN = ZoneInfo("America/New_York")
# 2026-07-17 12:00 EDT / 03:00 EDT expressed in UTC.
_NOON_LOCAL = datetime(2026, 7, 17, 16, 0, tzinfo=UTC)
_NIGHT_LOCAL = datetime(2026, 7, 17, 7, 0, tzinfo=UTC)


class FakePublicationGateway:
    def __init__(self) -> None:
        self.scheduled_calls: list[str] = []
        self.announcement_calls: list[tuple[str, tuple[int, ...], int | None]] = []
        self.update_calls: list[tuple[str, int, int, tuple[int, ...]]] = []
        # Kept beside the call tuples rather than inside them so the routing
        # tests can assert on channels without rewriting every existing
        # assertion about roles.
        self.announcement_channels: list[int | None] = []
        self.update_channels: list[int | None] = []
        self.announcement_users: list[tuple[int, ...]] = []
        self.update_users: list[tuple[int, ...]] = []
        self.announcement_error: Exception | None = None
        self.remove_calls: list[tuple[int | None, int | None, int | None]] = []
        self.remove_error: Exception | None = None
        self.copy_updates: list[tuple[int | None, int, tuple[int, ...]]] = []
        self.copy_error: Exception | None = None

    async def create_or_find_scheduled_event(self, event: EventRecord) -> int:
        self.scheduled_calls.append(event.id)
        return 7001

    async def create_or_find_announcement(
        self,
        event: EventRecord,
        role_ids: tuple[int, ...],
        scheduled_event_id: int,
        channel_id: int | None = None,
        user_ids: tuple[int, ...] = (),
    ) -> int:
        self.announcement_calls.append((event.id, role_ids, scheduled_event_id))
        self.announcement_channels.append(channel_id)
        self.announcement_users.append(user_ids)
        if self.announcement_error is not None:
            raise self.announcement_error
        return 8001

    async def update_published_event(
        self,
        event: EventRecord,
        scheduled_event_id: int,
        announcement_message_id: int,
        role_ids: tuple[int, ...],
        channel_id: int | None = None,
        user_ids: tuple[int, ...] = (),
    ) -> None:
        self.update_calls.append(
            (event.id, scheduled_event_id, announcement_message_id, role_ids)
        )
        self.update_channels.append(channel_id)
        self.update_users.append(user_ids)

    async def update_announcement(
        self,
        event: EventRecord,
        scheduled_event_id: int | None,
        announcement_message_id: int,
        role_ids: tuple[int, ...],
        channel_id: int | None = None,
        user_ids: tuple[int, ...] = (),
    ) -> None:
        self.copy_updates.append((channel_id, announcement_message_id, role_ids))
        if self.copy_error is not None:
            raise self.copy_error

    async def remove_published_event(
        self,
        scheduled_event_id: int | None,
        announcement_message_id: int | None,
        channel_id: int | None = None,
    ) -> dict[str, bool]:
        self.remove_calls.append((scheduled_event_id, announcement_message_id, channel_id))
        if self.remove_error is not None:
            raise self.remove_error
        return {
            "announcement_deleted": announcement_message_id is not None,
            "scheduled_event_deleted": scheduled_event_id is not None,
        }


async def _approved_event(repository, complete_event) -> EventRecord:
    stored = await repository.upsert_discovered(complete_event, ScoreResult(score=10, reasons=()))
    return await repository.approve(stored.event.id, reviewer_id=42)


async def _queue_of_three(repository, complete_event) -> list[str]:
    """Approve three events with staggered dates; return IDs soonest-first."""
    ids: list[str] = []
    for day, suffix in ((25, "late"), (18, "soon"), (20, "middle")):
        event = replace(
            complete_event,
            source_event_id=f"queued-{suffix}",
            title=f"Queued Show {suffix}",
            starts_at=complete_event.starts_at.replace(day=day),
            ends_at=complete_event.ends_at.replace(day=day),
        )
        approved = await _approved_event(repository, event)
        ids.append(approved.id)
    return [ids[1], ids[2], ids[0]]  # soonest (18), middle (20), late (25)


@pytest.mark.asyncio
async def test_nearby_venue_events_flagged_as_duplicates(repository, complete_event) -> None:
    first = await repository.upsert_discovered(
        complete_event, ScoreResult(score=20, reasons=())
    )
    # A listing the arrival matcher leaves alone (another name on the door an
    # hour later) is still pointed out on the review card.
    hour_later = replace(
        complete_event,
        source_event_id="dupe-listing",
        title="Somebody Else Entirely",
        starts_at=complete_event.starts_at.replace(hour=21),
        ends_at=complete_event.ends_at.replace(hour=23, minute=30),
    )
    second = await repository.upsert_discovered(hour_later, ScoreResult(score=20, reasons=()))
    assert second.created

    nearby = await repository.find_nearby_venue_events(first.event)
    assert [event.id for event in nearby] == [second.event.id]

    far_away = replace(
        complete_event,
        source_event_id="different-venue",
        title="Unrelated Show",
        venue="Another Room",
        location="Another Room, New York, NY",
    )
    third = await repository.upsert_discovered(far_away, ScoreResult(score=20, reasons=()))
    assert await repository.find_nearby_venue_events(third.event) == []


@pytest.mark.asyncio
async def test_rsvp_round_trip_and_state_changes(repository, complete_event) -> None:
    stored = await repository.upsert_discovered(
        complete_event, ScoreResult(score=10, reasons=())
    )
    event_id = stored.event.id

    await repository.upsert_rsvp(event_id, 1, "casey", "going")
    await repository.upsert_rsvp(event_id, 2, "sam", "interested")
    await repository.upsert_rsvp(event_id, 3, "vic", "going")
    assert await repository.get_rsvps(event_id) == {
        "going": ["casey", "vic"],
        "interested": ["sam"],
    }

    # Changing your answer moves you, never duplicates you.
    await repository.upsert_rsvp(event_id, 1, "casey", "declined")
    groups = await repository.get_rsvps(event_id)
    assert groups["going"] == ["vic"]
    assert groups["declined"] == ["casey"]

    with pytest.raises(ValueError, match="Unknown RSVP state"):
        await repository.upsert_rsvp(event_id, 4, "eve", "maybe")


@pytest.mark.asyncio
async def test_announcement_registrations_listed_for_published_events(
    repository, complete_event
) -> None:
    event = await _approved_event(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)
    await service.publish(event.id)

    assert await repository.list_announcement_registrations() == [(event.id, 8001)]


def test_rsvp_summary_formats_counts_and_overflow() -> None:
    from music_event_bot.discord.rsvp import rsvp_summary

    assert rsvp_summary({}) is None
    summary = rsvp_summary(
        {"going": [f"user{i}" for i in range(12)], "declined": ["one"]}
    )
    assert summary is not None
    assert "**Going (12)**" in summary
    assert "+2 more" in summary
    assert "**Can't go (1)**: one" in summary
    assert "Interested" not in summary


def test_announcement_embed_adds_whos_in_field_only_when_rsvps_exist() -> None:
    from music_event_bot.discord.rsvp import announcement_embed
    from tests.test_discord_bot import _record

    empty = announcement_embed(_record(), {})
    assert all(field.name != "Who's in" for field in empty.fields)

    populated = announcement_embed(_record(), {"going": ["casey"]})
    fields = {field.name: field.value for field in populated.fields}
    assert "**Going (1)**: casey" in fields["Who's in"]


@pytest.mark.asyncio
async def test_drain_respects_quiet_hours(repository, complete_event) -> None:
    await _queue_of_three(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)

    published = await service.drain_approved(
        limit_per_hour=10,
        start_hour=6,
        end_hour=24,
        timezone=_EASTERN,
        now=_NIGHT_LOCAL,  # 3 AM local: nobody gets pinged
    )
    assert published == 0
    assert gateway.announcement_calls == []


@pytest.mark.asyncio
async def test_drain_publishes_soonest_first_within_budget(
    repository, complete_event
) -> None:
    soonest_first = await _queue_of_three(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)

    # Real clock with a full-day window: the budget check compares against
    # the real timestamps that publish() writes.
    published = await service.drain_approved(
        limit_per_hour=2,
        start_hour=0,
        end_hour=24,
        timezone=_EASTERN,
    )
    assert published == 2
    assert gateway.scheduled_calls == soonest_first[:2]

    # The two publications just made consume this hour's budget entirely.
    again = await service.drain_approved(
        limit_per_hour=2,
        start_hour=0,
        end_hour=24,
        timezone=_EASTERN,
    )
    assert again == 0
    assert len(gateway.scheduled_calls) == 2

    # A pacing value of 0 disables the drain entirely.
    assert (
        await service.drain_approved(
            limit_per_hour=0, start_hour=0, end_hour=24, timezone=_EASTERN
        )
        == 0
    )


@pytest.mark.asyncio
async def test_multiple_roles_tagged_and_fallback_suppressed(
    repository, complete_event
) -> None:
    from dataclasses import replace

    crossover = replace(complete_event, genres=("Punk", "Metal", "Rock"))
    event = await _approved_event(repository, crossover)
    await repository.seed_genre_roles({"punk": 1, "metal": 2, "rock": 99})
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway, fallback_role_ids=frozenset({99}))

    await service.publish(event.id)
    # Both specific roles are tagged; the catch-all role is suppressed
    # because specific matches exist.
    assert gateway.announcement_calls == [(event.id, (2, 1), 7001)]


@pytest.mark.asyncio
async def test_fallback_role_used_when_nothing_specific_matches(
    repository, complete_event
) -> None:
    from dataclasses import replace

    generic = replace(complete_event, genres=("Rock",))
    event = await _approved_event(repository, generic)
    await repository.seed_genre_roles({"rock": 99})
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway, fallback_role_ids=frozenset({99}))

    await service.publish(event.id)
    assert gateway.announcement_calls == [(event.id, (99,), 7001)]


@pytest.mark.asyncio
async def test_artist_tags_vote_for_roles_when_genres_miss(
    repository, complete_event
) -> None:
    from dataclasses import replace

    # The source supplied no usable genre labels, but the lineup's cached
    # tags still identify the right community role.
    unlabeled = replace(
        complete_event, genres=(), artist="The Body", artists=("The Body", "Dis Fig")
    )
    event = await _approved_event(repository, unlabeled)
    await repository.seed_genre_roles({"metal": 5, "other music": 99})
    await repository.store_artist_tags(
        "the body", [("sludge metal", 100), ("doom metal", 80)]
    )
    await repository.store_tag_mappings(
        {
            "sludge metal": (("metal",), ("metal",)),
            "doom metal": (("metal",), ("metal",)),
        },
        "test-model",
    )
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway, fallback_role_ids=frozenset({99}))

    await service.publish(event.id)
    assert gateway.announcement_calls == [(event.id, (5,), 7001)]


@pytest.mark.asyncio
async def test_catchall_pinged_when_nothing_matches_at_all(
    repository, complete_event
) -> None:
    from dataclasses import replace

    mystery = replace(complete_event, genres=(), artists=())
    event = await _approved_event(repository, mystery)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway, fallback_role_ids=frozenset({99}))

    await service.publish(event.id)
    # Publishing silently was the old behavior; the catch-all role now hears
    # about events no mapping recognizes.
    assert gateway.announcement_calls == [(event.id, (99,), 7001)]


@pytest.mark.asyncio
async def test_publish_survives_scheduled_event_cap(repository, complete_event) -> None:
    """At Discord's 100-event cap the announcement still goes out."""

    class CappedGateway(FakePublicationGateway):
        async def create_or_find_scheduled_event(self, event: EventRecord) -> int | None:
            self.scheduled_calls.append(event.id)
            return None

    event = await _approved_event(repository, complete_event)
    gateway = CappedGateway()
    service = PublicationService(repository, gateway)

    published = await service.publish(event.id)
    assert published.status is EventStatus.PUBLISHED
    assert gateway.announcement_calls[0][0] == event.id
    assert gateway.announcement_calls[0][2] is None
    publication = await repository.get_publication(event.id)
    assert publication is not None
    assert publication["scheduled_event_id"] is None
    assert publication["announcement_message_id"] is not None


@pytest.mark.asyncio
async def test_last_resort_pings_music_catchall_only(repository, complete_event) -> None:
    from dataclasses import replace

    # Ticketmaster's "other" genre maps to no role: only the music catch-all
    # should hear about it, not every "other"-bucket community.
    mystery = replace(complete_event, genres=("other",), artists=())
    event = await _approved_event(repository, mystery)
    gateway = FakePublicationGateway()
    service = PublicationService(
        repository,
        gateway,
        fallback_role_ids=frozenset({98, 99}),
        catchall_role_ids=frozenset({99}),
    )

    await service.publish(event.id)
    assert gateway.announcement_calls == [(event.id, (99,), 7001)]


@pytest.mark.asyncio
async def test_publish_records_success_and_reuses_existing_external_resources(
    repository, complete_event
) -> None:
    event = await _approved_event(repository, complete_event)
    await repository.set_genre_role("indie rock", 1234)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)

    first = await service.publish(event.id)
    second = await service.publish(event.id)
    publication = await repository.get_publication(event.id)

    assert first.status is EventStatus.PUBLISHED
    assert second.status is EventStatus.PUBLISHED
    assert gateway.scheduled_calls == [event.id]
    assert gateway.announcement_calls == [(event.id, (1234,), 7001)]
    assert publication is not None
    assert publication["state"] == "published"
    assert publication["scheduled_event_id"] == "7001"
    assert publication["announcement_message_id"] == "8001"
    assert publication["attempts"] == 2


@pytest.mark.asyncio
async def test_publish_marks_failure_and_retry_preserves_created_scheduled_event(
    repository, complete_event
) -> None:
    event = await _approved_event(repository, complete_event)
    gateway = FakePublicationGateway()
    gateway.announcement_error = RuntimeError("announcement delivery failed")
    service = PublicationService(repository, gateway)

    with pytest.raises(RuntimeError, match="announcement delivery failed"):
        await service.publish(event.id)

    failed_event = await repository.get_event(event.id)
    failed_publication = await repository.get_publication(event.id)
    assert failed_event is not None
    assert failed_event.status is EventStatus.PUBLISH_FAILED
    assert failed_publication is not None
    assert failed_publication["state"] == "failed"
    assert failed_publication["scheduled_event_id"] == "7001"
    assert failed_publication["announcement_message_id"] is None
    assert failed_publication["attempts"] == 1
    assert failed_publication["last_error"] == "announcement delivery failed"

    gateway.announcement_error = None
    retried = await service.publish(event.id)
    completed_publication = await repository.get_publication(event.id)

    assert retried.status is EventStatus.PUBLISHED
    assert gateway.scheduled_calls == [event.id]
    assert gateway.announcement_calls == [(event.id, (), 7001), (event.id, (), 7001)]
    assert completed_publication is not None
    assert completed_publication["state"] == "published"
    assert completed_publication["attempts"] == 2


@pytest.mark.asyncio
async def test_publish_refuses_an_act_blocklisted_after_approval(
    repository, complete_event
) -> None:
    """The blocklist filtered only at ingest, so approval could predate the entry.

    An act added to the roster after its show was already approved sailed
    straight through the publish queue to the community.
    """
    approved = await _approved_event(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(
        repository,
        gateway,
        blocklist=Blocklist(
            entries={"the example ensemble": ("The Example Ensemble", "community decision")}
        ),
    )

    with pytest.raises(ValueError, match="blocklist"):
        await service.publish(approved.id)

    # Nothing reached Discord at all -- not even the scheduled event, which is
    # created before the announcement.
    assert gateway.scheduled_calls == []
    assert gateway.announcement_calls == []
    stored = await repository.get_event(approved.id)
    assert stored is not None
    assert stored.status is EventStatus.PUBLISH_FAILED
    publication = await repository.get_publication(approved.id)
    assert publication is not None
    assert "blocklist" in publication["last_error"]


@pytest.mark.asyncio
async def test_retract_pulls_a_published_event_back_out(repository, complete_event) -> None:
    """A roster decision can arrive after the show was already announced."""
    approved = await _approved_event(repository, complete_event)
    service = PublicationService(repository, FakePublicationGateway())
    published = await service.publish(approved.id)
    assert published.status is EventStatus.PUBLISHED

    # reject() refuses this state by design, which left no way to record the
    # decision at all.
    with pytest.raises(ValueError):
        await repository.reject(approved.id, reviewer_id=42, reason="too late")

    await repository.retract(approved.id, reviewer_id=42, reason="blocked act on the bill")

    stored = await repository.get_event(approved.id)
    assert stored is not None
    assert stored.status is EventStatus.REJECTED
    # The publication row survives, so the announcement it points at stays
    # traceable -- taking that down is a separate, external step.
    publication = await repository.get_publication(approved.id)
    assert publication is not None
    assert publication["announcement_message_id"] is not None


@pytest.mark.asyncio
async def test_retract_refuses_an_event_still_in_review(repository, complete_event) -> None:
    """retract() is for what already went out; reject() covers the review queue."""
    stored = await repository.upsert_discovered(
        complete_event, ScoreResult(score=10, reasons=())
    )
    with pytest.raises(ValueError, match="not approved/published"):
        await repository.retract(stored.event.id, reviewer_id=42, reason="wrong tool")


@pytest.mark.asyncio
async def test_service_retract_takes_down_announcement_and_scheduled_event(
    repository, complete_event
) -> None:
    approved = await _approved_event(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway, announcement_channel_id=_MAIN_CHANNEL)
    await service.publish(approved.id)

    removed = await service.retract(approved.id, reviewer_id=42, reason="tribute act")

    assert removed == {"announcement_deleted": True, "scheduled_event_deleted": True}
    assert gateway.remove_calls == [(7001, 8001, _MAIN_CHANNEL)]
    stored = await repository.get_event(approved.id)
    assert stored is not None
    assert stored.status is EventStatus.REJECTED


@pytest.mark.asyncio
async def test_service_retract_leaves_row_published_when_discord_fails(
    repository, complete_event
) -> None:
    """A failed delete must stay re-runnable, not orphan a live announcement."""
    approved = await _approved_event(repository, complete_event)
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)
    await service.publish(approved.id)
    gateway.remove_error = RuntimeError("Discord is down")

    with pytest.raises(RuntimeError):
        await service.retract(approved.id, reviewer_id=42, reason="tribute act")

    stored = await repository.get_event(approved.id)
    assert stored is not None
    assert stored.status is EventStatus.PUBLISHED


@pytest.mark.asyncio
async def test_service_retract_refuses_an_event_still_in_review(
    repository, complete_event
) -> None:
    stored = await repository.upsert_discovered(
        complete_event, ScoreResult(score=10, reasons=())
    )
    gateway = FakePublicationGateway()
    service = PublicationService(repository, gateway)

    with pytest.raises(ValueError, match="only approved or published"):
        await service.retract(stored.event.id, reviewer_id=42, reason="wrong tool")
    assert gateway.remove_calls == []


# Downtown Pittsburgh, matching the configured default home point.
_HOME = GeoPoint(40.4406, -79.9959)
_MAIN_CHANNEL = 500
_REGIONAL_CHANNEL = 501
# Mr Smalls in Millvale (~4 mi) and The Dance Cave in Toronto (~220 mi).
_LOCAL_COORDS = (40.4795, -79.9767)
_TORONTO_COORDS = (43.6650, -79.4103)


def _split_service(repository, gateway, **kwargs) -> PublicationService:
    return PublicationService(
        repository,
        gateway,
        announcement_channel_id=_MAIN_CHANNEL,
        regional_announcement_channel_id=_REGIONAL_CHANNEL,
        home=_HOME,
        local_radius_miles=75,
        **kwargs,
    )


async def _approved_at(
    repository, complete_event, coords, suffix: str, location: str | None = None
) -> EventRecord:
    latitude, longitude = coords if coords else (None, None)
    return await _approved_event(
        repository,
        replace(
            complete_event,
            source_event_id=f"geo-{suffix}",
            title=f"Show {suffix}",
            location=location or complete_event.location,
            venue_latitude=latitude,
            venue_longitude=longitude,
        ),
    )


@pytest.mark.asyncio
async def test_distant_show_goes_to_the_regional_channel_without_role_pings(
    repository, complete_event
) -> None:
    """The Toronto complaint: role mentions are a union, so a member cannot
    hold the goth role for local shows and drop it for distant ones. The
    split has to happen before Discord sees the message."""
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "toronto")
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()

    await _split_service(repository, gateway).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (), 7001)]
    assert gateway.announcement_channels == [_REGIONAL_CHANNEL]


@pytest.mark.asyncio
async def test_local_show_keeps_its_role_pings_in_the_main_channel(
    repository, complete_event
) -> None:
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "millvale")
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()

    await _split_service(repository, gateway).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (1,), 7001)]
    assert gateway.announcement_channels == [_MAIN_CHANNEL]


@pytest.mark.asyncio
async def test_show_without_coordinates_is_treated_as_local(
    repository, complete_event
) -> None:
    """A DIY room the address book does not cover is likelier to be in town
    than four states away, and burying a local show is the worse failure."""
    event = await _approved_at(
        repository, complete_event, None, "unmapped", location="Basement, 12 Some St"
    )
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()

    await _split_service(repository, gateway).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (1,), 7001)]
    assert gateway.announcement_channels == [_MAIN_CHANNEL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "channel"),
    [
        # A one-off release show the calendar added; no Ticketmaster row at
        # Black Circle to borrow coordinates from.
        ("Black Circle, 2201 E 46th St, Indianapolis, IN 46205", _REGIONAL_CHANNEL),
        # Inside a local state, but a roster metro past the radius.
        ("Skully's Music-Diner, 1151 N High St, Columbus, OH 43201", _REGIONAL_CHANNEL),
        # Inside a local state and not in the roster: Wheeling is ~50 mi out.
        ("The Ruby Room, 1 Main St, Wheeling, WV 26003", _MAIN_CHANNEL),
        # A roster metro inside the radius.
        ("Gooskis, 3117 Brereton St, Pittsburgh, PA 15219", _MAIN_CHANNEL),
    ],
)
async def test_show_without_coordinates_is_routed_by_its_address(
    repository, complete_event, location, channel
) -> None:
    event = await _approved_at(repository, complete_event, None, "addressed", location=location)
    gateway = FakePublicationGateway()

    await _split_service(
        repository, gateway, local_states=frozenset({"PA", "OH", "WV", "MD"})
    ).publish(event.id)

    assert gateway.announcement_channels == [channel]


@pytest.mark.asyncio
async def test_without_a_regional_channel_everything_routes_as_before(
    repository, complete_event
) -> None:
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "no-split")
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()
    service = PublicationService(
        repository,
        gateway,
        announcement_channel_id=_MAIN_CHANNEL,
        home=_HOME,
        local_radius_miles=75,
    )

    await service.publish(event.id)

    assert gateway.announcement_calls == [(event.id, (1,), 7001)]
    assert gateway.announcement_channels == [_MAIN_CHANNEL]


@pytest.mark.asyncio
async def test_publication_records_the_channel_it_announced_in(
    repository, complete_event
) -> None:
    """Announcements are re-found by scanning one channel's history for the
    event marker; without the channel on the row, a crash mid-publish would
    rescan the wrong one and post the show twice."""
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "recorded")
    gateway = FakePublicationGateway()

    await _split_service(repository, gateway).publish(event.id)

    publication = await repository.get_publication(event.id)
    assert publication is not None
    assert publication["announcement_channel_id"] == str(_REGIONAL_CHANNEL)


@pytest.mark.asyncio
async def test_edits_stay_on_the_card_channel_and_never_add_a_ping(
    repository, complete_event
) -> None:
    """A venue correction can move an event across the local boundary long
    after publication. The message cannot move with it, and a card posted
    silently must not gain a role ping on its next edit."""
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "moved")
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()
    service = _split_service(repository, gateway)
    await service.publish(event.id)

    async with repository.database.connect() as connection:
        await connection.execute(
            "UPDATE events SET venue_latitude = ?, venue_longitude = ? WHERE id = ?",
            (*_LOCAL_COORDS, event.id),
        )
        await connection.commit()
    await service.update_existing(event.id)

    assert gateway.update_channels == [_REGIONAL_CHANNEL]
    assert gateway.update_calls[0][3] == ()


@pytest.mark.asyncio
async def test_legacy_card_without_a_stored_channel_is_edited_in_the_main_channel(
    repository, complete_event
) -> None:
    """Every card published before the split lives in the main channel.
    Routing one of those edits by distance would send an artwork backfill to
    the regional channel to edit a message that is not there."""
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "legacy")
    gateway = FakePublicationGateway()
    plain = PublicationService(repository, gateway, announcement_channel_id=_MAIN_CHANNEL)
    await plain.publish(event.id)
    async with repository.database.connect() as connection:
        await connection.execute(
            "UPDATE publications SET announcement_channel_id = NULL WHERE event_id = ?",
            (event.id,),
        )
        await connection.commit()

    await _split_service(repository, gateway).update_existing(event.id)

    assert gateway.update_channels == [_MAIN_CHANNEL]


@pytest.mark.asyncio
async def test_shadow_mode_changes_nothing_that_goes_out(
    repository, complete_event, caplog
) -> None:
    """The point of shadow is that it is measurable and invisible: the
    announcement still pings the roles it always did."""
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "shadow")
    await repository.seed_genre_roles({"indie rock": 1})
    await repository.upsert_user_profile(
        7,
        display_name="Avery",
        metro="pittsburgh",
        travel_band="road-trip",
        daily_ping_cap=5,
        source="role-seed",
    )
    await repository.add_user_taste(7, "genre", ("indie rock",), source="role-seed")
    gateway = FakePublicationGateway()
    service = PublicationService(
        repository,
        gateway,
        announcement_channel_id=_MAIN_CHANNEL,
        personal_delivery="shadow",
        bucket_roles={"indie rock": 1},
    )

    with caplog.at_level("INFO"):
        await service.publish(event.id)

    assert gateway.announcement_calls == [(event.id, (1,), 7001)]
    assert "Shadow delivery" in caplog.text and "Avery" in caplog.text
    assert gateway.announcement_users == [()]


@pytest.mark.asyncio
async def test_shadow_reports_a_member_the_metro_filter_would_drop(
    repository, complete_event, caplog
) -> None:
    event = await _approved_at(repository, complete_event, _TORONTO_COORDS, "shadow-far")
    await repository.seed_genre_roles({"indie rock": 1})
    await repository.upsert_user_profile(
        7,
        display_name="Avery",
        metro="pittsburgh",
        travel_band="in-town",
        daily_ping_cap=5,
        source="role-seed",
    )
    await repository.add_user_taste(7, "genre", ("indie rock",), source="role-seed")
    gateway = FakePublicationGateway()
    service = PublicationService(
        repository,
        gateway,
        announcement_channel_id=_MAIN_CHANNEL,
        personal_delivery="shadow",
        bucket_roles={"indie rock": 1},
    )

    with caplog.at_level("INFO"):
        await service.publish(event.id)

    assert "would mention 0 (nobody), queue 0, 1 out of range" in caplog.text


@pytest.mark.asyncio
async def test_delivery_off_does_no_profile_work(repository, complete_event, caplog) -> None:
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "no-shadow")
    gateway = FakePublicationGateway()
    with caplog.at_level("INFO"):
        await PublicationService(repository, gateway).publish(event.id)
    assert "Shadow delivery" not in caplog.text


async def _profiled(repository, user_id: int, name: str, *, cap: int = 5, band: str = "road-trip"):
    await repository.upsert_user_profile(
        user_id,
        display_name=name,
        metro="pittsburgh",
        travel_band=band,
        daily_ping_cap=cap,
        source="role-seed",
    )
    await repository.add_user_taste(user_id, "genre", ("indie rock",), source="role-seed")


def _live_service(repository, gateway, **kwargs) -> PublicationService:
    return PublicationService(
        repository,
        gateway,
        announcement_channel_id=_MAIN_CHANNEL,
        personal_delivery="on",
        bucket_roles={"indie rock": 1},
        timezone=_EASTERN,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_on_replaces_role_pings_with_the_members_who_matched(
    repository, complete_event
) -> None:
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "live")
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery")
    gateway = FakePublicationGateway()

    await _live_service(repository, gateway).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (), 7001)]
    assert gateway.announcement_users == [(7,)]
    assert await repository.get_pinged_users(event.id) == (7,)


@pytest.mark.asyncio
async def test_an_event_matching_nobody_posts_silently(repository, complete_event) -> None:
    """Decided over falling back to the catch-all role: the channel stays a
    complete listing without pinging a community that did not ask for it."""
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "unmatched")
    await repository.seed_genre_roles({"indie rock": 1, "other music": 99})
    await repository.upsert_user_profile(
        7, display_name="Avery", metro="pittsburgh", travel_band="road-trip",
        daily_ping_cap=5, source="role-seed",
    )
    await repository.add_user_taste(7, "genre", ("goth",), source="role-seed")
    gateway = FakePublicationGateway()

    await _live_service(
        repository, gateway, catchall_role_ids=frozenset({99})
    ).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (), 7001)]
    assert gateway.announcement_users == [()]


@pytest.mark.asyncio
async def test_with_no_profiles_seeded_role_pings_stay(
    repository, complete_event, caplog
) -> None:
    """The whole server going quiet on a config typo is the one failure this
    must not have."""
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "unseeded")
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()

    with caplog.at_level("WARNING"):
        await _live_service(repository, gateway).publish(event.id)

    assert gateway.announcement_calls == [(event.id, (1,), 7001)]
    assert "no profiles are seeded" in caplog.text


@pytest.mark.asyncio
async def test_overflow_past_the_daily_cap_is_queued_not_dropped(
    repository, complete_event
) -> None:
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery", cap=1)
    gateway = FakePublicationGateway()
    service = _live_service(repository, gateway)

    first = await _approved_at(repository, complete_event, _LOCAL_COORDS, "cap-1")
    second = await _approved_at(repository, complete_event, _LOCAL_COORDS, "cap-2")
    await service.publish(first.id)
    await service.publish(second.id)

    assert gateway.announcement_users == [(7,), ()]
    queued = await repository.list_queued_notifications()
    assert [event.id for event, _users in queued] == [second.id]
    assert queued[0][1] == [7]


@pytest.mark.asyncio
async def test_queued_items_expire_once_their_show_has_started(
    repository, complete_event
) -> None:
    """A catch-up post pointing at a gig that began last night is worse than
    silence, and leaving them queued is what makes the backlog a lag machine."""
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery", cap=1)
    gateway = FakePublicationGateway()
    service = _live_service(repository, gateway)
    first = await _approved_at(repository, complete_event, _LOCAL_COORDS, "exp-1")
    second = await _approved_at(repository, complete_event, _LOCAL_COORDS, "exp-2")
    await service.publish(first.id)
    await service.publish(second.id)
    assert len(await repository.list_queued_notifications()) == 1

    # complete_event starts 2026-07-12; anything after that has begun.
    dropped = await repository.expire_stale_queued(datetime(2026, 8, 1, tzinfo=UTC))

    assert dropped == 1
    assert await repository.list_queued_notifications() == []


@pytest.mark.asyncio
async def test_delivering_a_catchup_clears_the_queue(repository, complete_event) -> None:
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery", cap=1)
    gateway = FakePublicationGateway()
    service = _live_service(repository, gateway)
    first = await _approved_at(repository, complete_event, _LOCAL_COORDS, "drain-1")
    second = await _approved_at(repository, complete_event, _LOCAL_COORDS, "drain-2")
    await service.publish(first.id)
    await service.publish(second.id)

    await repository.mark_notifications_delivered((second.id,))

    assert await repository.list_queued_notifications() == []
    # Delivered is not pinged: the catch-up post does not retroactively count
    # against a budget that was already spent.
    assert await repository.get_pinged_users(second.id) == ()


@pytest.mark.asyncio
async def test_edits_name_who_was_actually_pinged_not_who_matches_now(
    repository, complete_event
) -> None:
    """An artwork backfill weeks later must not rewrite history because
    someone has since changed their profile."""
    event = await _approved_at(repository, complete_event, _LOCAL_COORDS, "edit-live")
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery")
    gateway = FakePublicationGateway()
    service = _live_service(repository, gateway)
    await service.publish(event.id)

    await _profiled(repository, 8, "Rowan")
    await service.update_existing(event.id)

    assert gateway.update_users == [(7,)]


@pytest.mark.asyncio
async def test_a_followed_act_reaches_a_member_whose_ordinary_budget_is_gone(
    repository, complete_event
) -> None:
    """The reserve in the live path: the show you follow still reaches you
    even though it published after your budget filled."""
    await repository.seed_genre_roles({"indie rock": 1})
    await _profiled(repository, 7, "Avery", cap=2)
    await repository.set_user_taste(7, "artist", "liturgy", 1)
    gateway = FakePublicationGateway()
    # cap 2, 1 reserved -> one ordinary match, then only a followed act.
    service = _live_service(repository, gateway, reserved_ping_slots=1)

    ordinary_one = await _approved_at(repository, complete_event, _LOCAL_COORDS, "ord-1")
    ordinary_two = await _approved_at(repository, complete_event, _LOCAL_COORDS, "ord-2")
    followed = await _approved_event(
        repository,
        replace(
            complete_event,
            source_event_id="geo-followed",
            title="Liturgy",
            artist="Liturgy",
            artists=("Liturgy",),
            venue_latitude=_LOCAL_COORDS[0],
            venue_longitude=_LOCAL_COORDS[1],
        ),
    )
    for event_id in (ordinary_one.id, ordinary_two.id, followed.id):
        await service.publish(event_id)

    assert gateway.announcement_users == [(7,), (), (7,)]
    queued = await repository.list_queued_notifications()
    assert [event.id for event, _users in queued] == [ordinary_two.id]


@pytest.mark.asyncio
async def test_unfollowing_survives_a_reseed_and_lowers_the_score(repository) -> None:
    """Both signs are stored, so an unfollowed act is evidence too."""
    await repository.upsert_user_profile(
        7,
        display_name="Avery",
        metro="pittsburgh",
        travel_band="road-trip",
        daily_ping_cap=5,
        source="role-seed",
    )
    await repository.set_user_taste(7, "artist", "liturgy", -1)

    weighted = await repository.list_user_taste_weighted("artist")

    assert weighted == {7: {"liturgy": -1}}
    # The positive-only view never sees it, so nothing treats it as a follow.
    assert await repository.list_user_taste("artist") == {}


_HUB_CHANNEL = 502
_AKRON_COORDS = (41.0849, -81.5160)
_YOUNGSTOWN_COORDS = (41.1026, -80.6984)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coords", "location", "channels"),
    [
        (_AKRON_COORDS, None, [_HUB_CHANNEL]),
        # No coordinates, placed by its town.
        (None, "Mahall's, 13200 Madison Ave, Lakewood, OH 44107", [_HUB_CHANNEL]),
        # Same town name, wrong state.
        (None, "Some Hall, 1 Main St, Lakewood, CO 80226", [_REGIONAL_CHANNEL]),
        (_TORONTO_COORDS, None, [_REGIONAL_CHANNEL]),
        (_LOCAL_COORDS, None, [_MAIN_CHANNEL]),
        # Westside Bowl, Youngstown: 63 miles from home, in reach of both.
        (_YOUNGSTOWN_COORDS, None, [_MAIN_CHANNEL, _HUB_CHANNEL]),
    ],
)
async def test_a_hub_gets_its_shows_and_shares_the_ones_near_home(
    repository, complete_event, coords, location, channels
) -> None:
    event = await _approved_at(repository, complete_event, coords, "hub", location=location)
    await repository.seed_genre_roles({"indie rock": 1})
    gateway = FakePublicationGateway()

    await _split_service(
        repository,
        gateway,
        local_states=frozenset({"PA", "OH", "WV", "MD"}),
        hubs=(Hub(metro("akron-canton"), _HUB_CHANNEL),),
    ).publish(event.id)

    assert gateway.announcement_channels == channels
    # Only the main channel's card pings, never the copy.
    assert [roles for _, roles, _ in gateway.announcement_calls] == [
        (1,) if channel == _MAIN_CHANNEL else () for channel in channels
    ]


async def _published_in_both(repository, complete_event, gateway, suffix: str):
    event = await _approved_at(repository, complete_event, _YOUNGSTOWN_COORDS, suffix)
    await repository.seed_genre_roles({"indie rock": 1})
    service = _split_service(
        repository, gateway, hubs=(Hub(metro("akron-canton"), _HUB_CHANNEL),)
    )
    await service.publish(event.id)
    return event, service


@pytest.mark.asyncio
async def test_both_cards_of_a_shared_show_are_tracked_edited_and_retracted(
    repository, complete_event
) -> None:
    gateway = FakePublicationGateway()
    event, service = await _published_in_both(repository, complete_event, gateway, "shared")

    # RSVP buttons come back on both cards after a restart.
    registered = await repository.list_announcement_registrations()
    assert registered == [(event.id, 8001), (event.id, 8001)]

    await service.update_existing(event.id)
    assert (gateway.update_channels, gateway.copy_updates) == (
        [_MAIN_CHANNEL],
        [(_HUB_CHANNEL, 8001, ())],
    )

    # A copy deleted by hand does not make later edits fail.
    gateway.copy_error = RuntimeError("Unknown Message")
    await service.update_existing(event.id)
    assert gateway.update_channels == [_MAIN_CHANNEL, _MAIN_CHANNEL]

    await service.retract(event.id, reviewer_id=42)
    assert gateway.remove_calls == [(None, 8001, _HUB_CHANNEL), (7001, 8001, _MAIN_CHANNEL)]


@pytest.mark.asyncio
async def test_retrying_after_a_failed_copy_does_not_repost_the_first_card(
    repository, complete_event
) -> None:
    class HubRefuses(FakePublicationGateway):
        refuse = True

        async def create_or_find_announcement(
            self, event, roles, scheduled, channel=None, users=()
        ):
            if channel == _HUB_CHANNEL and self.refuse:
                raise PermissionError("Missing Access")
            return await super().create_or_find_announcement(
                event, roles, scheduled, channel, users
            )

    gateway = HubRefuses()
    with pytest.raises(PermissionError):
        await _published_in_both(repository, complete_event, gateway, "refused")
    (failed,) = await repository.list_events(EventStatus.PUBLISH_FAILED)

    gateway.refuse = False
    service = _split_service(
        repository, gateway, hubs=(Hub(metro("akron-canton"), _HUB_CHANNEL),)
    )
    await service.publish(failed.id)
    await service.publish(failed.id)

    assert gateway.announcement_channels == [_MAIN_CHANNEL, _HUB_CHANNEL]


@pytest.mark.asyncio
async def test_a_hub_without_a_channel_leaves_its_shows_in_the_regional_one(
    repository, complete_event
) -> None:
    event = await _approved_at(repository, complete_event, _AKRON_COORDS, "hub-null")
    gateway = FakePublicationGateway()

    await _split_service(repository, gateway, hubs=(Hub(metro("akron-canton")),)).publish(event.id)

    assert gateway.announcement_channels == [_REGIONAL_CHANNEL]


@pytest.mark.asyncio
async def test_editing_a_card_in_a_hub_channel_never_adds_role_pings(
    repository, complete_event
) -> None:
    event = await _approved_at(repository, complete_event, _AKRON_COORDS, "hub-edit")
    await repository.seed_genre_roles({"indie rock": 1})
    service = _split_service(
        repository, FakePublicationGateway(), hubs=(Hub(metro("akron-canton"), _HUB_CHANNEL),)
    )

    routing = await service._routing_for(event, channel_id=_HUB_CHANNEL)

    assert (routing.channel_id, routing.role_ids) == (_HUB_CHANNEL, ())
