"""Whether two listings are one show that sources describe differently.

Sources legitimately disagree about what a show is called: "Ensiferum" from the
venue's own feed against "Winter Storm Over North America 2026: Ensiferum &
Firewind" from arcane.city, at the same room an hour apart because one quotes
doors and the other showtime. The exact fingerprint cannot see that, so this
is the looser test, used both when a listing arrives and by the dedupe command.
"""

from __future__ import annotations

from music_event_bot.domain.normalization import normalize_text

# Doors-vs-showtime is the disagreement worth absorbing; sources routinely
# differ by an hour on the same bill. Two-and-a-half hours is an early and a
# late set, which are different tickets, so the window stops short of it.
SAME_SHOW_WINDOW_MINUTES = 90

_TITLE_NOISE = frozenset(
    """
    the a an and with at w presents tour live plus of for in on feat ft
    featuring special guest guests night show vol us usa north america american
    free all ages
    """.split()
)


def _title_tokens(title: str) -> set[str]:
    return {
        token
        for token in normalize_text(title).split()
        if len(token) >= 3 and token not in _TITLE_NOISE
    }


def _numbers(normalized: str) -> set[str]:
    return {token for token in normalized.split() if token.isdigit()}


def titles_describe_one_show(left: str, right: str) -> bool:
    """Whether two titles plausibly name the same bill.

    Containment covers a headliner listed against the full bill ("Ensiferum"
    inside "...: Ensiferum & Firewind"); it is by whole words, so "Low" is not
    found inside "Slow Death". Otherwise most of the shorter title's
    distinctive words must appear in the longer one, which keeps two different
    bands at one venue apart while tolerating a tour subtitle.

    Titles whose numbers disagree are different shows: "Emo Night Vol. 3" is
    not "Emo Night Vol. 4", and "Stage 1" is not "Stage 2". A number only one
    of them carries (a tour's year, a radio station's frequency) is fine.
    """
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return False
    if a == b:
        return True
    left_numbers, right_numbers = _numbers(a), _numbers(b)
    if not (left_numbers <= right_numbers or right_numbers <= left_numbers):
        return False
    if f" {a} " in f" {b} " or f" {b} " in f" {a} ":
        return True
    left_tokens, right_tokens = _title_tokens(left), _title_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    overlap = left_tokens & right_tokens
    return len(overlap) / min(len(left_tokens), len(right_tokens)) >= 0.6
