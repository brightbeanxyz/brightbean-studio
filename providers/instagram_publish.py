"""Optional container fields shared by the two Instagram providers.

Instagram via Facebook Login and Instagram Login both create media containers
on the same IG User Media edge, so the optional fields the composer can set
are mapped onto the container payload here, once, for both.

https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
"""

from __future__ import annotations

import contextlib
import re

# Meta: "A list of up to 3 instagram usernames as collaborators", for feed
# images, Reels and carousels; "Not supported for Stories".
MAX_COLLABORATORS = 3

# Instagram usernames: up to 30 letters, digits, periods and underscores, with
# no leading, trailing or doubled period. Meta refuses the whole container for
# a collaborator it cannot use, so a typo caught at save time is a post that
# does not fail at publish time hours later.
_USERNAME_RE = re.compile(r"(?!\.)(?!.*\.\.)[A-Za-z0-9._]{1,30}(?<!\.)")


def ai_disclosure_fields(extra: dict) -> dict:
    """``is_ai_generated``: the creator's self-disclosure of AI use.

    Meta requires the disclosure before sharing realistic video or
    realistic-sounding audio that was made or altered with AI (its own example
    is a Reel narrated by a realistic AI voiceover), and the app only offers it
    at share time, so a scheduler that cannot send it cannot publish that kind
    of post compliantly.

    The reference rules the field out on carousel children only, so carousels
    carry it on the parent container. Stories are left alone: the field is not
    documented for them, and a rejected field would fail the whole publish.
    """
    return {"is_ai_generated": True} if extra.get("is_ai_generated") else {}


def reel_cover_fields(extra: dict) -> dict:
    """``thumb_offset``: the frame, in milliseconds, used as the Reel's cover.

    Without it Instagram takes the first frame, which in edited videos is often
    a blank intro. The composer stores the offset under the same
    ``video_cover_timestamp_ms`` key as the TikTok cover, from the same frame
    picker. A missing, negative or unparseable value sends nothing, so
    Instagram keeps its default rather than rejecting the container.
    """
    cover_ms = extra.get("video_cover_timestamp_ms")
    if cover_ms is None or isinstance(cover_ms, bool):
        return {}
    with contextlib.suppress(TypeError, ValueError):
        cover_ms = int(cover_ms)
        if cover_ms >= 0:
            return {"thumb_offset": cover_ms}
    return {}


def clean_collaborators(value: object) -> list[str]:
    """Usernames from free text or a list: no "@", no blanks, no repeats.

    Usernames are case-insensitive, so ``@Alpha`` and ``alpha`` are one
    collaborator. The list is not trimmed to ``MAX_COLLABORATORS``: dropping a
    name silently would publish a post the author did not ask for, so the
    composer rejects an over-long list instead.
    """
    if isinstance(value, str):
        parts = re.split(r"[\s,]+", value)
    elif isinstance(value, list | tuple):
        parts = [str(v) for v in value]
    else:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for part in parts:
        name = part.strip().lstrip("@")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def collaborators_error(names: list[str]) -> str | None:
    """Why Instagram would refuse these collaborators, or None.

    Only the count and the username format can be checked here: whether the
    account exists, and accepts the invite, is up to Instagram.
    """
    if len(names) > MAX_COLLABORATORS:
        return f"Instagram allows up to {MAX_COLLABORATORS} collaborators."
    invalid = [name for name in names if not _USERNAME_RE.fullmatch(name)]
    if invalid:
        return f"Not a valid Instagram username: {', '.join(invalid)}."
    return None


def collaborator_fields(extra: dict) -> dict:
    """``collaborators``: accounts invited to co-author the post.

    Sent on feed images, Reels and the carousel parent (not its children);
    callers leave Stories out, where Meta does not support the field.
    """
    names = clean_collaborators(extra.get("collaborators"))
    return {"collaborators": names} if names else {}
