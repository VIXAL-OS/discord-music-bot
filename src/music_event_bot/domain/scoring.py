from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from music_event_bot.domain.geography import GeoPoint, haversine_miles
from music_event_bot.domain.models import DiscoveredEvent, EventRecord, ScoreResult, TasteProfile
from music_event_bot.domain.normalization import normalize_genre, normalize_text

# Words that mark a title as an homage rather than the artist themselves.
# Only consulted for title-fallback matches; exact lineup matches are trusted.
_TRIBUTE_MARKERS = (
    "tribute",
    "experience",
    "plays ",
    "the music of",
    "celebration of",
    "songs of",
    "revue",
    "revisited",
)
_LOCAL_TRIBUTE_MILES = 40

# Reason prefix for a genre members follow; the discovery gate keys on it.
FOLLOWED_BY_MEMBERS = "followed by members: "

# What may follow the headliner in a bill title: punctuation that starts a
# support list, tour name or venue ("Distant: Into Despair Tour", "Oso Oso,
# Leisure Hour", "Knox @ KEMBA Live!"), a connective word, or the end. Dashes,
# slashes and joiners only count with a space before them, so "Jay-Z", "AC/DC"
# and "Blink-182" never read as "Jay", "AC" or "Blink" headlining.
_BILL_BREAK = (
    r"(?:\s*$|\s*[,:;|@(\[]|\s+[-–—/+&]|\s+(?:w/|with|feat\.?|featuring|x|vs\.?)\s)"
)


@lru_cache(maxsize=4096)
def _headliner_pattern(normalized_name: str) -> re.Pattern[str]:
    tokens = (re.escape(token) for token in normalized_name.split())
    return re.compile(r"^\W*" + r"[\W_]+".join(tokens) + _BILL_BREAK, re.IGNORECASE)


def _title_headlined_by(title: str, normalized_name: str) -> bool:
    """True when the title opens with this act as its own billing.

    The lineup-less fallback used to dock any demoted name found anywhere in
    the title. That penalised support acts ("Febuary w/ Kaiba") and words
    inside other band names ("..., War Bond" docked as WAR), and either can
    knock a single genre match below the review gate. Demotion is meant for
    headliners, so the name must lead the title and end at a bill break.
    """
    if not normalized_name:
        return False
    folded = unicodedata.normalize("NFKC", title or "")
    return _headliner_pattern(normalized_name).search(folded) is not None


# Where one act's billing stops and the next thing starts in a title that came
# without a lineup: list punctuation, a spaced dash, or a connective word.
# Hyphens inside a name ("Jay-Z", "Blink-182") are not breaks.
_BILL_SEPARATOR = re.compile(
    r"\bw/|[,:;|@()\[\]/+&*•·]|\s[-–—]+(?=\s|$)|[–—]"
    r"|\b(?:with|feat|featuring|ft|x|vs|and|presents|pres|at"
    r"|live(?:\s+(?:in|at|from))?)\b\.?",
    re.IGNORECASE,
)
# Names that contain a separator themselves ("Florence + the Machine", "At the
# Gates", "Crosby, Stills, Nash & Young") are found by rejoining neighbours.
_MAX_JOINED_SEGMENTS = 4


@lru_cache(maxsize=4096)
def _billed_names(title: str) -> frozenset[str]:
    """Every name a lineup-less title bills as an act of its own.

    The title fallback used to accept a followed artist's name anywhere in the
    title as whole words. That read "ACR HEALTH BENEFIT" as HEALTH, "Ghost
    Note" as Ghost and "LOW TICKETS" as Low, and each scored a full artist
    match. A name now has to fill a whole stretch between separators:
    "Power Trip w/ Nails, 200 Stab Wounds" bills three acts, "Low Cut Connie"
    bills one, and it is not Low.
    """
    folded = unicodedata.normalize("NFKC", title or "")
    spans: list[tuple[int, int]] = []
    start = 0
    for separator in _BILL_SEPARATOR.finditer(folded):
        spans.append((start, separator.start()))
        start = separator.end()
    spans.append((start, len(folded)))
    names: set[str] = set()
    for first, (span_start, _) in enumerate(spans):
        for _, span_end in spans[first : first + _MAX_JOINED_SEGMENTS]:
            if name := normalize_text(folded[span_start:span_end]):
                names.add(name)
    return frozenset(names)


def score_event(
    event: DiscoveredEvent | EventRecord,
    profile: TasteProfile,
    *,
    home: GeoPoint | None = None,
    max_travel_radius_miles: int = 350,
) -> ScoreResult:
    title = normalize_text(event.title)
    artist = normalize_text(event.artist)
    venue = normalize_text(event.venue)
    event_genres = {normalize_genre(genre) for genre in event.genres}

    affinity_score = 0
    reasons: list[str] = []

    # Distance is computed first so tribute demotion can reason about it.
    location_bonus = 0
    distance_miles: float | None = None
    if (
        home is not None
        and event.venue_latitude is not None
        and event.venue_longitude is not None
        and max_travel_radius_miles > 0
    ):
        venue_point = GeoPoint(event.venue_latitude, event.venue_longitude)
        distance_miles = haversine_miles(home, venue_point)
        if distance_miles <= max_travel_radius_miles:
            remaining = max(0.0, 1 - distance_miles / max_travel_radius_miles)
            location_bonus = round(20 * remaining**2)

    # Prefer exact matching against the structured lineup (every act on the
    # bill). Fall back to the title only when the source provided no lineup,
    # and then only to a name the title bills as an act — title text also
    # names other bands and marketing copy ("All Time Low", "LOW TICKETS").
    # A tribute title keeps the looser whole-word test: "The Depeche Mode
    # Experience" never bills Depeche Mode, and that is the point of it.
    event_artists = {normalize_text(name) for name in event.artists}
    event_artists.discard("")
    title_padded = f" {title} "
    title_is_tribute = any(marker in title for marker in _TRIBUTE_MARKERS)
    matched_artist = False
    for preferred in profile.artists:
        preferred_normalized = normalize_text(preferred)
        if not preferred_normalized:
            continue
        exact = preferred_normalized == artist or preferred_normalized in event_artists
        in_title = not event_artists and f" {preferred_normalized} " in title_padded
        if not exact and not in_title:
            continue
        if in_title and title_is_tribute:
            # "STRANGELOVE - The Depeche Mode Experience" is not Depeche
            # Mode. A local tribute night can still reach review; a distant
            # one cannot pass the gate on this evidence alone.
            local = distance_miles is not None and distance_miles <= _LOCAL_TRIBUTE_MILES
            affinity_score += 25 if local else 10
            reasons.append(
                f"possible tribute: {preferred}" + (" (local)" if local else "")
            )
        elif exact or preferred_normalized in _billed_names(event.title):
            affinity_score += 60
            reasons.append(f"artist match: {preferred}")
        else:
            # The words are in the title, but inside something else.
            continue
        matched_artist = True
        break

    # One match per normalized genre, so alias spellings ("alt rock",
    # "alternative", "alternative rock") cannot stack.
    strong_by_norm: dict[str, str] = {}
    for preferred in profile.genres:
        normalized = normalize_genre(preferred)
        if normalized in event_genres and normalized not in strong_by_norm:
            strong_by_norm[normalized] = preferred
    matching_genres = sorted(strong_by_norm.values())
    # A genre named in the title is evidence too: club nights and DIY
    # listings ("Obsidian Goth Night", "Emo Night") carry no tag metadata.
    title_genre_by_norm: dict[str, str] = {}
    for preferred in profile.genres:
        normalized = normalize_genre(preferred)
        if (
            normalized
            and normalized not in strong_by_norm
            and normalized not in title_genre_by_norm
            and f" {normalized} " in title_padded
        ):
            title_genre_by_norm[normalized] = preferred
    title_genre_matches = sorted(title_genre_by_norm.values())
    strong_count = len(matching_genres) + len(title_genre_matches)
    if strong_count:
        affinity_score += min(30, 15 * strong_count)
        if matching_genres:
            reasons.append(f"genre match: {', '.join(matching_genres)}")
        if title_genre_matches:
            reasons.append(f"genre in title: {', '.join(title_genre_matches)}")

    weak_by_norm: dict[str, str] = {}
    for preferred in profile.weak_genres:
        normalized = normalize_genre(preferred)
        if (
            normalized in event_genres
            and normalized not in strong_by_norm
            and normalized not in title_genre_by_norm
            and normalized not in weak_by_norm
        ):
            weak_by_norm[normalized] = preferred
    weak_matches = sorted(weak_by_norm.values())
    if weak_matches:
        affinity_score += min(10, 5 * len(weak_matches))
        reasons.append(f"related genre match: {', '.join(weak_matches)}")

    # Genres members follow themselves ("my friends love emo"). Labelled, never
    # scored: the curator's ranking stays the curator's, and the gate reads
    # this reason to let the show into review anyway.
    followed: list[str] = []
    followers: set[str] = set()
    for genre, names in profile.followed_genres:
        if normalize_genre(genre) in event_genres:
            followed.append(genre)
            followers.update(names)
    if followed:
        reasons.append(
            f"{FOLLOWED_BY_MEMBERS}{', '.join(sorted(followed))} "
            f"({', '.join(sorted(followers, key=str.casefold))})"
        )

    # A pinned venue is corroboration, not a ticket in: 10 points cannot pass
    # the review gate without a matching artist or genre.
    for preferred in profile.venues:
        preferred_normalized = normalize_text(preferred)
        if preferred_normalized and preferred_normalized == venue:
            affinity_score += 10
            reasons.append(f"venue match: {preferred}")
            break

    # Negative evidence from review history: a headliner whose genre-matched
    # events were rejected gets docked, not banned — strong enough evidence
    # elsewhere on the bill (a liked support act) still surfaces the show.
    if not matched_artist and profile.demoted_artists:
        demoted: dict[str, str] = {}
        for name in profile.demoted_artists:
            normalized = normalize_text(name)
            if normalized:
                demoted.setdefault(normalized, name)
        lineup = (normalize_text(name) for name in event.artists)
        headliner = artist or next((name for name in lineup if name), "")
        hit = demoted.get(headliner, "")
        if not hit and not event_artists and not artist:
            hit = next(
                (
                    display
                    for normalized, display in demoted.items()
                    if _title_headlined_by(event.title, normalized)
                ),
                "",
            )
        if hit:
            affinity_score = max(0, affinity_score - 15)
            reasons.append(f"previously rejected artist: {hit} (-15)")

    if location_bonus and distance_miles is not None:
        reasons.append(
            f"distance preference: +{location_bonus} ({distance_miles:.0f} mi from home)"
        )

    return ScoreResult(
        score=min(affinity_score + location_bonus, 100),
        reasons=tuple(reasons),
        affinity_score=affinity_score,
        location_bonus=location_bonus,
        distance_miles=distance_miles,
    )
