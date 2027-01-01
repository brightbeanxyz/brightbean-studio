"""Views for the Post Composer (F-2.1)."""

import base64
import contextlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
from dateutil import parser as date_parser
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache, caches
from django.core.exceptions import PermissionDenied, SuspiciousOperation, ValidationError
from django.db import models, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.text import get_text_list
from django.views.decorators.http import require_GET, require_POST

from apps.common.validators import (
    is_safe_url,
    parse_and_truncate_tag_string,
    parse_and_truncate_youtube_tag_string,
    safe_xml_fromstring,
)
from apps.media_library.models import MediaAsset
from apps.media_library.validators import ALLOWED_MIME_TYPES, get_accepted_file_types, sniff_mime
from apps.members.decorators import membership_permissions, require_permission, require_post_edit
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers import is_video_only, requires_media
from providers.instagram_publish import clean_collaborators, collaborators_error
from providers.tiktok import VALID_PRIVACY_LEVELS as TIKTOK_PRIVACY_LEVELS

from .forms import ContentCategoryForm, PostForm
from .models import (
    ContentCategory,
    Feed,
    Idea,
    IdeaGroup,
    IdeaMedia,
    PlatformPost,
    Post,
    PostMedia,
    PostTemplate,
    PostVersion,
    Tag,
    normalize_media_ids,
    resolve_media_assets,
)
from .services import (
    _require_approval_gate_passes,
    media_blocker,
    media_change_blocker,
    platform_post_media_types,
    post_media_types,
    publish_blocker,
    require_publishable,
    usable_media_types,
)
from .status import READONLY_STATUSES, derive_post_status

logger = logging.getLogger(__name__)

MAX_CSV_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB cap on CSV planner imports

# Shown when every posting slot within the lookahead horizon is already taken.
_QUEUE_FULL_MSG = "No open posting slot within the scheduling horizon — add posting slots or free one up."


def _get_workspace(request, workspace_id):
    """Resolve workspace and enforce membership check."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not request.user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    has_membership = WorkspaceMembership.objects.filter(
        user=request.user,
        workspace=workspace,
    ).exists()
    if not has_membership:
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _is_valid_uuid(value):
    try:
        uuid.UUID(value)
    except (ValueError, TypeError):
        return False
    return True


def _parse_selected_account_ids(raw):
    """Split a comma-separated ``selected_accounts`` value into account IDs.

    Non-UUID entries are dropped: they can only come from a crafted or
    corrupted request, and letting them reach a UUIDField lookup raises
    ValidationError (an unhandled 500) instead of being ignored.
    """
    return [s.strip() for s in (raw or "").split(",") if s.strip() and _is_valid_uuid(s.strip())]


def _get_account_scope(request):
    """Return the validated ``account_scope`` POST value, or ``None`` when unscoped.

    The hidden input is server-rendered from a UUID-validated ``?account=``
    param, so a malformed value means a crafted or corrupted request —
    reject it outright (HTTP 400) rather than guessing which rows to touch.
    """
    scope = request.POST.get("account_scope", "").strip()
    if not scope:
        return None
    if not _is_valid_uuid(scope):
        raise SuspiciousOperation("Malformed account_scope.")
    return scope


def _remove_deselected_platform_posts(request, post, selected_ids):
    """Delete PlatformPosts the user deselected in the composer form.

    When the composer was opened scoped to a single account
    (``?account=`` → hidden ``account_scope`` input), the form only renders
    that account, so ``selected_ids`` is NOT the complete desired set —
    restrict deletion to the scoped account to keep siblings intact.
    Published/publishing rows are never deleted by deselection (explicit
    post deletion remains the user's call — see PlatformPost.PROTECTED_STATUSES).
    """
    qs = post.platform_posts.exclude(social_account_id__in=selected_ids)
    scope = _get_account_scope(request)
    if scope:
        qs = qs.filter(social_account_id=scope)
    qs.exclude(status__in=PlatformPost.PROTECTED_STATUSES).delete()


def _scoped_platform_post_ids(request, post):
    """PlatformPost IDs inside the composer's ``account_scope``, or ``None`` when unscoped."""
    scope = _get_account_scope(request)
    if not scope:
        return None
    return list(post.platform_posts.filter(social_account_id=scope).values_list("id", flat=True))


def _match_scope(children, scope):
    """The PlatformPosts in ``children`` belonging to ``scope``, an account UUID.

    Returns every child when ``scope`` is empty, and none when it is set but
    unparseable. Compares UUID *objects*, never their strings: ``uuid.UUID``
    accepts any case, but ``str()`` of one is always lowercase, so a
    differently-cased ``?account=`` would silently match nothing.
    """
    if not scope:
        return list(children)
    try:
        wanted = uuid.UUID(str(scope))
    except (ValueError, TypeError):
        return []
    return [pp for pp in children if pp.social_account_id == wanted]


def _gated_children(children, scope):
    """The children a read-only decision should weigh, given ``scope``.

    Like ``_match_scope``, except an unmatched scope falls back to the whole
    list. That fallback is load-bearing: without it ``?account=<id of an
    account with no row on this post>`` would leave the caller looking at an
    empty list, which reads as "nothing published here" and reopens a live post
    for editing. An unmatched scope must never be *more* permissive than no
    scope at all.
    """
    return _match_scope(children, scope) or list(children)


def _children_are_locked(children):
    """Whether every one of ``children`` is published or mid-publish.

    The *server's* rule, used by the save and autosave endpoints: a row in
    ``PROTECTED_STATUSES`` can no longer be written, so when they all are there
    is nothing left to save. Deliberately narrower than
    ``_children_are_readonly`` — see there.
    """
    return bool(children) and all(pp.status in PlatformPost.PROTECTED_STATUSES for pp in children)


def _children_are_readonly(children):
    """Whether the composer should stop *offering* to change ``children``.

    The *UI's* rule, and wider than ``_children_are_locked``: a
    partially-published post still holds a writable failed child, so the server
    keeps accepting scoped writes to it, but the aggregate is a finished
    publish and the action bar steps back and points at Clone instead.

    The two rules disagree on exactly that case, on purpose. The UI is the
    stricter side, so the asymmetry only ever hides an affordance — it never
    lets a write through that ``_children_are_locked`` would refuse. Change one
    and you almost certainly need to think about the other.
    """
    return derive_post_status([pp.status for pp in children]) in READONLY_STATUSES


def _is_readonly_write(request, post):
    """Whether every PlatformPost this request would touch has already published.

    Backs the composer's read-only banner on the server: once a post is live (or
    mid-publish) there is nothing left to write, so the save and autosave paths
    must stop rewriting its content and re-stamping ``scheduled_at``.

    Scoped requests (``account_scope``) weigh only that child, mirroring the
    scoped composer: a failed channel on a partially-published post stays
    workable, and Clone remains the retry path for the published ones. A post
    with no children yet (a brand-new draft) is never read-only.
    """
    # Only three columns are needed; skip hydrating captions and platform_extra.
    children = list(post.platform_posts.only("id", "status", "social_account_id"))
    return _children_are_locked(_gated_children(children, _get_account_scope(request)))


def _readonly_rejection(request, post):
    """A 400 for a write to an already-published post, or ``None`` to proceed.

    ``{"errors": {...}}`` is the only shape the composer renders as a readable
    message (see ``onFormSaved`` in compose.html); ``PermissionDenied`` would
    return Django's HTML 403 and degrade to the generic fallback toast.
    """
    if not _is_readonly_write(request, post):
        return None
    return JsonResponse(
        {
            "errors": {
                "status": "This post has already published and can't be edited. Use Clone to repost an editable copy."
            }
        },
        status=400,
    )


def _posted_media_override(request, account_id, workspace):
    """The media the composer submitted for one account's own use, as assets.

    ``None`` when the form had no media panel for the account (a save from
    somewhere other than the composer), so whatever is stored must be left
    alone. Otherwise the assets in order; an empty list means the account uses
    the post's media.
    """
    if f"override_media_panel_{account_id}" not in request.POST:
        return None
    ids = normalize_media_ids(request.POST.get(f"override_media_{account_id}", ""))
    return resolve_media_assets(ids, workspace)


# Instagram crops feed images to between 4:5 (portrait) and 1.91:1 (landscape),
# so the preview shows an image at its own ratio, clamped to that range.
_IG_FEED_MIN_RATIO = 4 / 5
_IG_FEED_MAX_RATIO = 1.91


def _preview_media_item(asset):
    """What the preview panel (and the composer's media state) needs for one asset."""
    item = {
        "id": str(asset.id),
        "url": asset.file.url if asset.file else "",
        # A video's own file can't stand in for its thumbnail in an <img>:
        # leave it blank so the composer draws a <video> frame instead.
        "thumb_url": asset.thumbnail.url
        if asset.thumbnail
        else ("" if asset.is_video or not asset.file else asset.file.url),
        "is_video": asset.is_video,
        "media_type": asset.media_type,
        "filename": asset.filename,
        "width": asset.width or 0,
        "height": asset.height or 0,
        "duration": asset.duration or 0,
        "ig_aspect": "",
    }
    if not asset.is_video and asset.width and asset.height:
        ratio = min(max(asset.width / asset.height, _IG_FEED_MIN_RATIO), _IG_FEED_MAX_RATIO)
        item["ig_aspect"] = f"{ratio:.4f}"
    return item


def _sync_platform_posts(request, post, workspace, initial_status=None):
    """Sync platform post selections from form data.

    When ``initial_status`` is given, newly-created PlatformPost rows are
    initialised to that status (e.g. ``"draft"``, ``"scheduled"``,
    ``"pending_review"``). Existing rows are not touched here — call
    ``_transition_post_children`` separately if you want to move them.
    """
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    _remove_deselected_platform_posts(request, post, selected_ids)
    for acc_id in selected_ids:
        try:
            account = SocialAccount.objects.get(id=acc_id, workspace=workspace)
        except SocialAccount.DoesNotExist:
            continue
        defaults = {}
        if initial_status:
            defaults["status"] = initial_status
        pp, _created = PlatformPost.objects.get_or_create(
            post=post,
            social_account=account,
            defaults=defaults,
        )
        override_title = request.POST.get(f"override_title_{acc_id}", "").strip()
        override_caption = request.POST.get(f"override_caption_{acc_id}", "").strip()
        override_comment = request.POST.get(f"override_comment_{acc_id}", "").strip()
        pp.platform_specific_title = override_title if override_title else None
        pp.platform_specific_caption = override_caption if override_caption else None
        pp.platform_specific_first_comment = override_comment if override_comment else None

        # This account's own media (e.g. a 4:5 image for Instagram while
        # Facebook keeps the post's 1:1). Stored only as ids the workspace may
        # use; an empty choice clears it so the account uses the post's media.
        # A published or publishing row keeps the media it actually sent, so
        # reopening or cloning the post shows that rather than a later edit.
        override_assets = _posted_media_override(request, acc_id, workspace)
        if override_assets is not None and pp.status not in PlatformPost.PROTECTED_STATUSES:
            pp.platform_specific_media = [str(asset.id) for asset in override_assets] or None

        # Per-platform extras
        if account.platform == "facebook" and f"facebook_panel_{acc_id}" in request.POST:
            # Gated on the panel's hidden marker, which the composer renders for
            # every selected Facebook account regardless of media: that keeps a
            # non-composer save from wiping extras it never rendered, while
            # still letting a composer save clear a hint whose video is gone.
            #
            # The Reel selector itself is omitted when the attachment set is not
            # exactly one video. Clearing an earlier choice in that case is what
            # stops removing or replacing media from leaving a stale Reel hint
            # that sends a text or image post to Facebook's Reel endpoint.
            extra = {**(pp.platform_extra or {})}
            facebook_post_type = request.POST.get(f"facebook_post_type_{acc_id}", "").strip()
            if pp.has_media_override:
                media_types = [asset.media_type for asset in pp.effective_media_assets()[:2]]
            else:
                media_types = list(post.media_attachments.values_list("media_asset__media_type", flat=True)[:2])
            has_exactly_one_video = media_types == ["video"]
            if facebook_post_type == "reel" and has_exactly_one_video:
                extra["post_type"] = "reel"
            else:
                # Only the deviation from the default is worth storing. A lone
                # video already infers PostType.VIDEO at publish time, so a
                # "video" hint restates what the media says and can only go
                # wrong: if the attachment is later swapped for an image
                # through the media endpoints, the hint would still route it to
                # Facebook's video endpoint. Choosing regular video therefore
                # clears the hint rather than recording it.
                extra.pop("post_type", None)
            pp.platform_extra = extra

        elif account.platform == "youtube":
            tags_list = parse_and_truncate_youtube_tag_string(request.POST.get(f"yt_tags_{acc_id}", ""))
            privacy_status = request.POST.get(f"yt_privacy_status_{acc_id}", "public")
            if privacy_status not in ("public", "unlisted", "private"):
                privacy_status = "public"
            thumb_id = request.POST.get(f"yt_thumbnail_asset_id_{acc_id}", "").strip() or None
            pp.platform_extra = {
                "privacy_status": privacy_status,
                "self_declared_made_for_kids": request.POST.get(f"yt_made_for_kids_{acc_id}") == "true",
                "tags": tags_list,
                "thumbnail_asset_id": thumb_id,
            }

        elif account.platform == "pinterest":
            board_id = request.POST.get(f"pin_board_id_{acc_id}", "").strip()
            if not board_id:
                board_id = (pp.platform_extra or {}).get("board_id") or None
            pp.platform_extra = {
                "board_id": board_id,
                "link_url": request.POST.get(f"pin_link_url_{acc_id}", "").strip() or None,
                "alt_text": request.POST.get(f"pin_alt_text_{acc_id}", "").strip() or None,
                "tag_products": request.POST.get(f"pin_tag_products_{acc_id}", "").strip() or None,
                "allow_comments": request.POST.get(f"pin_allow_comments_{acc_id}") == "true",
                "show_similar_products": request.POST.get(f"pin_show_similar_{acc_id}") == "true",
                "cover_image_asset_id": request.POST.get(f"pin_cover_image_asset_id_{acc_id}", "").strip() or None,
            }

        elif account.platform == "tiktok" and f"tiktok_privacy_level_{acc_id}" in request.POST:
            # Only rebuild extras when the TikTok panel was part of the form,
            # so non-composer saves can't wipe a previously chosen privacy level.
            privacy = request.POST.get(f"tiktok_privacy_level_{acc_id}", "").strip()
            if privacy not in TIKTOK_PRIVACY_LEVELS:
                # An empty/invalid submit (required-validation bypassed) must
                # not wipe a previously saved choice.
                privacy = (pp.platform_extra or {}).get("privacy_level", "")
            # Comment / Duet / Stitch are independent interaction settings —
            # TikTok's UX guidelines require a separate toggle per interaction,
            # each greyed out on its own when the creator disabled it.
            extra = {
                "disable_comment": request.POST.get(f"tiktok_allow_comment_{acc_id}") != "true",
                "disable_duet": request.POST.get(f"tiktok_allow_duet_{acc_id}") != "true",
                "disable_stitch": request.POST.get(f"tiktok_allow_stitch_{acc_id}") != "true",
                "brand_organic_toggle": request.POST.get(f"tiktok_brand_organic_{acc_id}") == "true",
                "brand_content_toggle": request.POST.get(f"tiktok_brand_content_{acc_id}") == "true",
                "is_aigc": request.POST.get(f"tiktok_is_aigc_{acc_id}") == "true",
            }
            if privacy:
                extra["privacy_level"] = privacy
            # Cover frame timestamp from the composer's frame picker; omitted
            # when blank/invalid so TikTok falls back to the first frame.
            # Parse with int() rather than str.isdigit() — isdigit() accepts
            # non-ASCII digits (e.g. "²", "١٢") that int() then rejects with an
            # unhandled ValueError.
            cover_ms = request.POST.get(f"tiktok_video_cover_timestamp_ms_{acc_id}", "").strip()
            if cover_ms:
                try:
                    cover_ms_val = int(cover_ms)
                except ValueError:
                    cover_ms_val = -1
                if cover_ms_val >= 0:
                    extra["video_cover_timestamp_ms"] = cover_ms_val
            pp.platform_extra = extra

        elif account.platform in ("instagram", "instagram_login"):
            _apply_instagram_settings(request, post, pp)

        pp.save()


def _apply_instagram_settings(request, post, pp):
    """Copy the composer's Instagram controls for ``pp`` into its platform_extra.

    Shared by the save and the autosave, so an autosave stores exactly what a
    save would. Leaves saving ``pp`` to the caller.

    Gated on the panel's hidden marker, like Facebook's: only a form that
    rendered these controls may change what they control, so a non-composer
    save never wipes the Story choice, the disclosure, the cover or the
    collaborators.
    """
    acc_id = pp.social_account_id
    if f"instagram_panel_{acc_id}" not in request.POST:
        return
    extra = {**(pp.platform_extra or {})}
    # Meta requires the AI disclosure for realistic AI-made video or
    # audio. Store it only when on: off is Instagram's default.
    if request.POST.get(f"instagram_is_ai_generated_{acc_id}") == "true":
        extra["is_ai_generated"] = True
    else:
        extra.pop("is_ai_generated", None)
    # The cover only means something for a lone video (a Reel). It is
    # cleared otherwise, so swapping the video can't leave a stale
    # offset pointing into a different clip. Parsed with int() for the
    # same reason as TikTok's: isdigit() accepts digits int() rejects.
    # Judged on what this account publishes: its own media when it has
    # some (like Facebook's Reel choice), else the post's.
    if pp.has_media_override:
        media_types = [asset.media_type for asset in pp.effective_media_assets()[:2]]
    else:
        media_types = list(post.media_attachments.values_list("media_asset__media_type", flat=True)[:2])
    # Story: same contract as the Facebook Reel selector. Recorded only
    # while exactly one image or video is attached; otherwise (feed, or a
    # stale choice after the media changed) a Story hint is cleared, so
    # the post resolves from its media as a feed post, Reel or carousel.
    # The composer only offers Story, so it leaves any other hint (a
    # "reel" set through the API) alone.
    instagram_post_type = request.POST.get(f"instagram_post_type_{acc_id}", "").strip()
    has_exactly_one_visual = len(media_types) == 1 and media_types[0] in ("image", "video")
    if instagram_post_type == "story" and has_exactly_one_visual:
        extra["post_type"] = "story"
    elif extra.get("post_type") == "story":
        extra.pop("post_type")
    cover_ms = request.POST.get(f"instagram_video_cover_timestamp_ms_{acc_id}", "").strip()
    try:
        cover_ms_val = int(cover_ms) if cover_ms else -1
    except ValueError:
        cover_ms_val = -1
    if media_types == ["video"] and cover_ms_val >= 0:
        extra["video_cover_timestamp_ms"] = cover_ms_val
    else:
        extra.pop("video_cover_timestamp_ms", None)
    # save_post has already refused a list Instagram would reject (see
    # _validate_instagram_collaborators); the check here keeps such a list
    # from ever being stored, which is all the autosave gets.
    collaborators = clean_collaborators(request.POST.get(f"instagram_collaborators_{acc_id}", ""))
    if not collaborators:
        extra.pop("collaborators", None)
    elif collaborators_error(collaborators) is None:
        extra["collaborators"] = collaborators
    pp.platform_extra = extra


def _validate_instagram_collaborators(request, workspace):
    """Refuse collaborators Instagram would reject, before anything is saved.

    Meta fails the whole container for more than three collaborators or a name
    it cannot use, so letting them through would only move the error to
    publish time, possibly hours later and unattended.

    ``instagram_collaborators_pending_<id>`` is text the chip field could not
    turn into a chip (a malformed name, or one over the limit). It is never
    stored, but a save with it is refused, so the post doesn't go ahead without
    a collaborator the author typed. Only the full save checks it: the
    autosave stores the accepted chips and ignores it.
    """
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not selected_ids:
        return None
    accounts = SocialAccount.objects.filter(
        id__in=selected_ids, workspace=workspace, platform__in=("instagram", "instagram_login")
    )
    for account in accounts:
        if f"instagram_panel_{account.id}" not in request.POST:
            continue
        names = clean_collaborators(request.POST.get(f"instagram_collaborators_{account.id}", ""))
        pending = request.POST.get(f"instagram_collaborators_pending_{account.id}", "").strip()
        error = collaborators_error(names + clean_collaborators(pending))
        if pending and not error:
            error = f"Add or remove the collaborator still being typed: {pending}."
        if error:
            return JsonResponse(
                {"errors": {"instagram_collaborators": f"{error} ({account.account_name})"}},
                status=400,
            )
    return None


def _validate_pinterest_board_selection(request, post, workspace):
    """Selected Pinterest accounts need a board before composer save/submit."""
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not selected_ids:
        return None

    accounts = SocialAccount.objects.filter(id__in=selected_ids, workspace=workspace, platform="pinterest")
    for account in accounts:
        acc_id = str(account.id)
        board_id = request.POST.get(f"pin_board_id_{acc_id}", "").strip()
        if not board_id and post.pk:
            board_id = (
                PlatformPost.objects.filter(post=post, social_account=account)
                .values_list("platform_extra__board_id", flat=True)
                .first()
                or ""
            )
        if not board_id:
            return JsonResponse(
                {"errors": {"pinterest_board": f"Select a Pinterest board for {account.account_name}."}},
                status=400,
            )
    return None


# save_post actions that hand children straight to the publisher. Submit and
# resubmit only start a review, so they are not among them.
_DIRECT_SCHEDULE_ACTIONS = frozenset({"schedule", "publish_now", "add_to_queue", "add_to_queue_priority"})
# A child in one of these has been through review, or is already committed.
_PAST_REVIEW_STATUSES = frozenset({"approved", "scheduled", "publishing", "published", "failed"})


def _approval_gate_rejection(request, workspace, post_id, action):
    """A 400 when ``action`` would commit an unreviewed child where review is required.

    In the required approval modes "every post must be approved ... before it
    can go out" (the approvals settings page). The schedule, queue and
    publish-now actions moved every selected child to ``scheduled`` and created
    new ones already scheduled, so a contributor's draft reached the publisher
    unreviewed. This applies to every role, as the REST /schedule route's gate
    does; selected children that are already approved schedule as before.
    """
    if action not in _DIRECT_SCHEDULE_ACTIONS:
        return None
    try:
        _require_approval_gate_passes(workspace)
    except ValueError as exc:
        message = str(exc)
    else:
        return None

    statuses = {}
    if post_id:
        statuses = {
            str(account_id): status
            for account_id, status in PlatformPost.objects.filter(post_id=post_id).values_list(
                "social_account_id", "status"
            )
        }
    # A selected account with no child yet would be created already scheduled.
    selected = [str(uuid.UUID(a)) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))]
    if any(statuses.get(account_id) not in _PAST_REVIEW_STATUSES for account_id in selected):
        return JsonResponse({"errors": {"approval": message}}, status=400)
    return None


# Actions that commit a post to publishing. A draft may still be waiting for
# its media, so saving one is never blocked on it.
_PUBLISH_COMMITTING_ACTIONS = frozenset(
    {
        "schedule",
        "publish_now",
        "add_to_queue",
        "add_to_queue_priority",
        "submit_for_approval",
        "resubmit_for_approval",
    }
)


def _composer_media_types(request, post, workspace) -> set[str]:
    """Usable media types on the post plus the uploads waiting to be attached."""
    media_types = post_media_types(post)
    # A post that has never been saved keeps its uploads in the session until
    # save_post attaches them, after this check has run.
    if post._state.adding:
        pending_ids = request.session.get(f"pending_media_{workspace.id}", [])
        media_types |= usable_media_types(MediaAsset.objects.filter(id__in=pending_ids, workspace=workspace))
    return media_types


def _validate_required_media(request, post, workspace, action):
    """Refuse to schedule a post without the media a selected platform needs.

    TikTok and YouTube publish only video; Instagram and Pinterest need an
    image or a video. Their providers refuse anything else, so such a post can
    only fail — usually after its other platforms have gone out, leaving it
    half-published for the user to repair by hand.
    """
    if action not in _PUBLISH_COMMITTING_ACTIONS:
        return None
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not selected_ids:
        return None

    accounts = list(SocialAccount.objects.filter(id__in=selected_ids, workspace=workspace))
    # Skip the media lookup when no selected platform cares about it.
    if not any(requires_media(account.platform) for account in accounts):
        return None
    post_types = None
    blocked = []
    for account in accounts:
        # An account with its own media is judged on that, not the post's.
        override_assets = _posted_media_override(request, account.id, workspace)
        if override_assets:
            media_types = usable_media_types(override_assets)
        elif override_assets is None and not post._state.adding:
            stored = post.platform_posts.filter(social_account=account).first()
            media_types = platform_post_media_types(stored) if stored and stored.has_media_override else None
        else:
            media_types = None
        if media_types is None:
            if post_types is None:
                post_types = _composer_media_types(request, post, workspace)
            media_types = post_types
        if media_blocker(account, media_types=media_types):
            blocked.append(account)
    if not blocked:
        return None

    # Worded apart from media_blocker's because this form can also be fixed by
    # deselecting the account, and it names every platform at once.
    video_only = sorted({a.get_platform_display() for a in blocked if is_video_only(a.platform)})
    any_media = sorted({a.get_platform_display() for a in blocked if not is_video_only(a.platform)})
    sentences = []
    if video_only:
        sentences.append(f"{get_text_list(video_only, 'and')} can only publish videos.")
    if any_media:
        verb = "needs" if len(any_media) == 1 else "need"
        sentences.append(f"{get_text_list(any_media, 'and')} {verb} an image or a video.")
    # A video satisfies every platform on the list, so ask for one when any
    # video-only platform is among them.
    wanted = "a video" if video_only else "an image or a video"
    which = "that account" if len(blocked) == 1 else "those accounts"
    sentences.append(f"Add {wanted} to this post, or deselect {which}.")
    return JsonResponse({"errors": {"media": " ".join(sentences)}}, status=400)


def _scheduled_override_blocker(request, post, workspace):
    """A 400 when a submitted media change would strand an already-scheduled channel.

    Saving a draft skips ``_validate_required_media``, but it still writes each
    channel's own media. Removing a scheduled TikTok row's only video that way
    would leave it queued to fail, so a changed override on a ``scheduled`` row
    is held to what the platform needs, as ``media_change_blocker`` holds a
    change to the post's own media.
    """
    if post._state.adding:
        return None
    selected = {str(uuid.UUID(a)) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))}
    children = post.platform_posts.filter(status=PlatformPost.Status.SCHEDULED).select_related("social_account")
    post_types = None
    for child in children:
        if str(child.social_account_id) not in selected:
            continue
        override_assets = _posted_media_override(request, child.social_account_id, workspace)
        if override_assets is None or [str(a.id) for a in override_assets] == child.media_override_ids:
            continue
        if override_assets:
            media_types = usable_media_types(override_assets)
        else:
            if post_types is None:
                post_types = post_media_types(post)
            media_types = post_types
        if media_blocker(child.social_account, media_types=media_types):
            platform = child.social_account.get_platform_display()
            need = "a video" if is_video_only(child.social_account.platform) else "an image or a video"
            message = (
                f"This post is scheduled to {platform}, which needs {need}. "
                f"Keep one in its media, or unschedule it for {platform} first."
            )
            return JsonResponse({"errors": {"media": message}}, status=400)
    return None


def _save_version(post, user):
    """Create a PostVersion snapshot."""
    from apps.social_accounts.youtube_compliance import authored_youtube_settings

    version_number = (post.versions.count()) + 1
    snapshot = {
        "title": post.title,
        "caption": post.caption,
        "first_comment": post.first_comment,
        "internal_notes": post.internal_notes,
        "tags": post.tags,
        "status": post.status,
        "scheduled_at": post.scheduled_at.isoformat() if post.scheduled_at else None,
        "platform_posts": [
            {
                "social_account_id": str(pp.social_account_id),
                "platform": pp.social_account.platform,
                "title_override": pp.platform_specific_title,
                "caption_override": pp.platform_specific_caption,
                "first_comment_override": pp.platform_specific_first_comment,
                "media_override": pp.media_override_ids,
                "platform_extra": authored_youtube_settings(pp.platform_extra)
                if pp.social_account.platform == "youtube"
                else pp.platform_extra or {},
            }
            for pp in post.platform_posts.select_related("social_account")
        ],
        "media": [
            {
                "media_asset_id": str(pm.media_asset_id),
                "position": pm.position,
                "alt_text": pm.alt_text,
            }
            for pm in post.media_attachments.all()
        ],
    }
    PostVersion.objects.create(
        post=post,
        version_number=version_number,
        snapshot=snapshot,
        created_by=user,
    )


def _resolve_queues_for_post(queue_id, workspace, post_data):
    """Resolve the Queues to add a post to.

    Returns a list of Queue objects - one per selected social account when
    no explicit ``queue_id`` is supplied by the composer form. If an explicit
    queue_id is provided it is used exclusively.
    """
    from apps.calendar.models import Queue

    if queue_id:
        q = Queue.objects.filter(id=queue_id, workspace=workspace, is_active=True).first()
        return [q] if q else []

    account_ids = _parse_selected_account_ids(post_data.get("selected_accounts", ""))
    if not account_ids:
        return []

    queues = list(
        Queue.objects.filter(workspace=workspace, is_active=True, social_account_id__in=account_ids).order_by(
            "created_at"
        )
    )
    # De-duplicate by social_account (one queue per account)
    seen = set()
    unique = []
    for q in queues:
        if q.social_account_id in seen:
            continue
        seen.add(q.social_account_id)
        unique.append(q)
    return unique


def _resolve_template_data(template_id, workspace):
    """Resolve a ?template= value into a template_data dict.

    Accepts either a numeric ID for a built-in template (defined in
    apps.composer.builtin_templates.TEMPLATES) or a UUID for a saved
    PostTemplate row. Returns ``None`` if the value is missing, malformed,
    or does not match any template.
    """
    if not template_id:
        return None
    # Built-in templates use numeric IDs.
    try:
        numeric_id = int(template_id)
    except (TypeError, ValueError):
        numeric_id = None
    if numeric_id is not None:
        from apps.composer.builtin_templates import TEMPLATES as BUILTIN_TEMPLATES

        for tpl in BUILTIN_TEMPLATES:
            if tpl.get("id") == numeric_id:
                return {
                    "caption": tpl.get("body", ""),
                    "tags": list(tpl.get("tags", [])),
                }
        return None
    # Fall back to PostTemplate UUID lookup.
    try:
        tpl = PostTemplate.objects.get(id=template_id, workspace=workspace)
    except (PostTemplate.DoesNotExist, ValidationError):
        return None
    return tpl.template_data


@login_required
@require_permission("create_posts")
def compose(request, workspace_id, post_id=None):
    """Render the full-page composer for creating or editing a post."""
    workspace = _get_workspace(request, workspace_id)

    # ?account= scopes the composer to one connected account (calendar links).
    # Validate it up front: a malformed value must behave as "unscoped" rather
    # than leak into UUID lookups (ValidationError → 500) or the hidden
    # account_scope input the save endpoints trust.
    account_filter = request.GET.get("account", "").strip()
    if account_filter and not _is_valid_uuid(account_filter):
        account_filter = ""

    # True when the Schedule Post panel is pre-filled from a draft's *proposed*
    # time rather than a committed schedule — the composer uses this to keep the
    # primary action as "Save Draft" instead of arming "schedule for real".
    schedule_prefill_is_proposed = False

    # Load existing post or prepare a blank one
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        # Enforce edit permissions: authors can edit their own posts,
        # but editing another user's post requires edit_others_posts.
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        form = PostForm(instance=post)
        # Prefer a committed schedule; fall back to a draft-stage proposal so
        # the Schedule Post panel shows whichever time the post carries.
        prefill_dt = post.scheduled_at or post.proposed_publish_at
        if prefill_dt:
            import zoneinfo

            tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
            local_dt = prefill_dt.astimezone(tz)
            form.initial["scheduled_date"] = local_dt.strftime("%Y-%m-%d")
            form.initial["scheduled_time"] = local_dt.strftime("%H:%M")
            schedule_prefill_is_proposed = post.scheduled_at is None
        # One fetch serves selected ids, extras, and the status checks below.
        platform_post_list = list(post.platform_posts.select_related("social_account"))
        # Matched strictly: the scoped form renders and selects only this account,
        # so an unmatched ?account= must select nothing. The read-only gate below
        # reuses the same match but falls back to every child — see _gated_children.
        scoped_platform_posts = _match_scope(platform_post_list, account_filter)
        selected_account_ids = [pp.social_account_id for pp in scoped_platform_posts]
        media_attachments = post.media_attachments.select_related("media_asset").all()
        platform_extras = {str(pp.social_account_id): (pp.platform_extra or {}) for pp in platform_post_list}
        template_data = None
    else:
        post = None
        # Pre-fill scheduled date/time from query params (e.g. when coming from calendar "+" CTA)
        initial = {}
        qs_date = request.GET.get("scheduled_date")
        qs_time = request.GET.get("scheduled_time")
        if qs_date:
            with contextlib.suppress(ValueError):
                initial["scheduled_date"] = datetime.strptime(qs_date, "%Y-%m-%d").date().isoformat()
        if qs_time:
            parsed_time = None
            for fmt in ("%H:%M", "%H:%M:%S"):
                try:
                    parsed_time = datetime.strptime(qs_time, fmt).time()
                    break
                except ValueError:
                    continue
            if parsed_time is not None:
                initial["scheduled_time"] = parsed_time.strftime("%H:%M")
        # Resolve ?template=<id> into template_data (supports both built-in int IDs
        # and PostTemplate UUIDs). Seed caption so it pre-fills the form.
        template_data = _resolve_template_data(request.GET.get("template"), workspace)
        if template_data and template_data.get("caption"):
            initial["caption"] = template_data["caption"]
        form = PostForm(initial=initial)
        platform_post_list = []
        scoped_platform_posts = []
        selected_account_ids = []
        media_attachments = []
        platform_extras = {}

    # Clear any stale pending media from previous compose sessions.
    # Each compose page load starts fresh; the upload flow re-populates
    # the session as the user adds files.
    from apps.media_library.models import MediaAsset

    session_key = f"pending_media_{workspace.id}"
    request.session.pop(session_key, None)
    pending_assets = MediaAsset.objects.none()

    # Connected social accounts for this workspace
    social_accounts = (
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        .order_by("platform", "account_name")
    )

    # When opening from calendar with a specific account, show only that account.
    if account_filter:
        social_accounts = social_accounts.filter(id=account_filter)
        if not post_id and social_accounts.exists():
            selected_account_ids = [account_filter]

    # Platform character limits for JS
    char_limits = {}
    for acc in social_accounts:
        cfg = dict(acc.field_config)
        cfg["supports_first_comment"] = acc.supports_first_comment()
        char_limits[str(acc.id)] = {
            "platform": acc.platform,
            "limit": acc.char_limit,
            # Each of these costs two characters once the provider escapes it,
            # so the live counter can charge for them as the user types.
            "escaped_chars": acc.escaped_chars,
            "name": acc.account_name or acc.account_handle,
            "youtube_url": f"https://www.youtube.com/channel/{acc.account_platform_id}"
            if acc.platform == "youtube"
            else "",
            **cfg,
        }

    # Workspace defaults
    default_first_comment = workspace.default_first_comment
    default_hashtags = workspace.default_hashtags

    # Categories for dropdown
    categories = ContentCategory.objects.for_workspace(workspace.id)

    # Queues for "Add to Queue" action
    from apps.calendar.models import Queue

    queues = (
        Queue.objects.for_workspace(workspace.id).filter(is_active=True).select_related("social_account", "category")
    )

    # Permissions for action buttons
    membership = request.workspace_membership
    perms = membership.effective_permissions if membership else {}
    can_publish = perms.get("publish_directly", False)
    can_approve = perms.get("approve_posts", False)
    ws_role = membership.workspace_role if membership else None
    can_view_internal_notes = ws_role not in ("client", "viewer") if ws_role else True

    # "Read-only" describes what the composer is actually *showing*. Opened
    # scoped to one account (``?account=``) only that child's status counts, so
    # a failed channel on a partially-published post stays workable; unscoped,
    # the aggregate decides. Clone is the escape hatch for the published ones.
    # _gated_children, not the strict match: an ?account= that names no row on
    # this post falls back to every child rather than reading as "nothing here".
    post_is_readonly = post is not None and _children_are_readonly(_gated_children(platform_post_list, account_filter))

    # Scoped away from the live channels, the composer would otherwise give no
    # sign they exist — and the caption being edited is shared with them. Name
    # them so the edit isn't made in ignorance of an already-published channel.
    scoped_ids = {pp.id for pp in scoped_platform_posts}
    live_siblings = (
        [pp for pp in platform_post_list if pp.id not in scoped_ids and pp.status in PlatformPost.PROTECTED_STATUSES]
        if not post_is_readonly
        else []
    )

    # Approval workflow context
    workflow_mode = workspace.approval_workflow_mode
    # A read-only post is done with the workflow — neither button applies.
    show_resubmit_button = not post_is_readonly and any(
        pp.status in ("changes_requested", "rejected", "approved") for pp in platform_post_list
    )
    # Fresh drafts get "Submit for Approval"; posts already in the workflow
    # (changes-requested / rejected / approved-but-edited) get "Resubmit" instead.
    show_submit_button = workflow_mode != "none" and not show_resubmit_button and not post_is_readonly
    # Once the post is committed to publishing, the Schedule Post panel re-times
    # a live schedule; while still a draft it captures a *proposed* time on save.
    # Mirror _capture_proposed_publish_at's guard exactly (scheduled_at OR a
    # committed child) so the hint, the JS schedule-arming, and the save path
    # never disagree.
    post_is_scheduled = post is not None and (
        post.scheduled_at is not None
        or any(pp.status in ("scheduled", "publishing", "published") for pp in platform_post_list)
    )

    # Approval history and comments for existing posts
    approval_history = []
    post_comments = []
    latest_feedback = None
    if post:
        from apps.approvals.models import ApprovalAction

        # Show recent history (bounded) — a heavily-cycled post can accumulate
        # unboundedly many actions; 50 is plenty for the timeline.
        approval_history = list(
            ApprovalAction.objects.filter(post=post).select_related("user").order_by("-created_at")[:50]
        )
        # Most recent reviewer feedback to surface in the edit banner.
        latest_feedback = next(
            (a for a in approval_history if a.action in ("changes_requested", "rejected") and a.comment),
            None,
        )
        from apps.approvals.comments import get_comments_for_post

        post_comments = get_comments_for_post(post, request.user)

    # Workspace tags for the tag dropdown
    all_tags = Tag.objects.for_workspace(workspace.id)

    # Failed platform posts with an error message — shown as a banner so the
    # user can see why a publish failed before retrying.
    failed_platform_posts = [
        pp for pp in platform_post_list if pp.status == PlatformPost.Status.FAILED and pp.publish_error
    ]

    # A first comment that failed leaves the post itself published, so it never
    # shows up in the banner above — without this the post looks fully
    # successful while the comment is silently missing.
    failed_first_comments = [
        pp for pp in platform_post_list if pp.first_comment_status == PlatformPost.FirstCommentStatus.FAILED
    ]

    # Build media_items for the initial preview render
    media_items = [_preview_media_item(att.media_asset) for att in media_attachments]
    if not media_items:
        media_items = [_preview_media_item(asset) for asset in pending_assets]

    # Saved per-account overrides, so reopening a post shows them (and a save
    # keeps them) instead of an empty "Customize" panel that clears them.
    platform_overrides = {}
    override_asset_ids = list(dict.fromkeys(aid for pp in platform_post_list for aid in pp.media_override_ids))
    override_assets_by_id = (
        {str(a.id): a for a in resolve_media_assets(override_asset_ids, workspace)} if override_asset_ids else {}
    )
    for pp in platform_post_list:
        override_media = [
            _preview_media_item(override_assets_by_id[aid])
            for aid in pp.media_override_ids
            if aid in override_assets_by_id
        ]
        if pp.platform_specific_title is None and pp.platform_specific_caption is None and not override_media:
            continue
        platform_overrides[str(pp.social_account_id)] = {
            "title": pp.platform_specific_title or "",
            "caption": pp.platform_specific_caption or "",
            "media": override_media,
        }

    # Resolve thumbnail/cover image URLs for per-account assets already saved
    thumb_ids = [
        extra.get("thumbnail_asset_id") for extra in platform_extras.values() if extra.get("thumbnail_asset_id")
    ]
    cover_ids = [
        extra.get("cover_image_asset_id") for extra in platform_extras.values() if extra.get("cover_image_asset_id")
    ]
    all_asset_ids = [aid for aid in thumb_ids + cover_ids if aid]
    asset_url_map = {}
    if all_asset_ids:
        for asset in MediaAsset.objects.filter(id__in=all_asset_ids, workspace=workspace):
            url = ""
            if asset.thumbnail:
                url = asset.thumbnail.url
            elif asset.file:
                url = asset.file.url
            asset_url_map[str(asset.id)] = url
    for _acc_id, extra in platform_extras.items():
        tid = extra.get("thumbnail_asset_id")
        if tid and tid in asset_url_map:
            extra["thumbnail_url"] = asset_url_map[tid]
        cid = extra.get("cover_image_asset_id")
        if cid and cid in asset_url_map:
            extra["cover_image_url"] = asset_url_map[cid]

    context = {
        "workspace": workspace,
        "post": post,
        "form": form,
        "social_accounts": social_accounts,
        "selected_account_ids": [str(aid) for aid in selected_account_ids],
        "platform_extras": platform_extras,
        "platform_overrides": platform_overrides,
        "media_attachments": media_attachments,
        "media_items": media_items,
        "char_limits": char_limits,
        "default_first_comment": default_first_comment,
        "default_hashtags": json.dumps(default_hashtags),
        "can_publish": can_publish,
        "can_approve": can_approve,
        "can_view_internal_notes": can_view_internal_notes,
        "is_edit": post is not None,
        "schedule_prefill_is_proposed": schedule_prefill_is_proposed,
        "post_is_scheduled": post_is_scheduled,
        "post_is_readonly": post_is_readonly,
        "live_siblings": live_siblings,
        "categories": categories,
        "queues": queues,
        "template_data_json": json.dumps(template_data) if template_data else "null",
        "workflow_mode": workflow_mode,
        "show_submit_button": show_submit_button,
        "show_resubmit_button": show_resubmit_button,
        "approval_history": approval_history,
        "latest_feedback": latest_feedback,
        "post_comments": post_comments,
        "pending_assets": pending_assets,
        "all_tags": all_tags,
        # When opened scoped to one account (?account=), the form only renders
        # that account — the save endpoints use this to leave siblings alone.
        "account_scope": account_filter if (post_id and account_filter) else "",
        "failed_platform_posts": failed_platform_posts,
        "failed_first_comments": failed_first_comments,
        "unsplash_enabled": bool(settings.UNSPLASH_ACCESS_KEY),
        # The file picker offers what upload_media will accept (it validates by
        # the bytes, through the media library), not every image/* and video/*.
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/compose.html", context)


def _transition_post_children(post, target, *, allow_via_draft=True, only=None):
    """Transition every (or selected) PlatformPost child of *post* to *target*.

    Returns ``(moved, skipped)`` lists of PlatformPost instances. Children
    already in the target state are left alone (counted as moved). For states
    that don't allow a direct transition, an intermediate hop through
    ``draft`` is attempted when ``allow_via_draft`` is True.

    ``only`` may be an iterable of PlatformPost IDs to restrict the operation
    to a subset of children.
    """
    children = post.platform_posts.all()
    if only is not None:
        only_ids = {str(x) for x in only}
        children = [pp for pp in children if str(pp.id) in only_ids]
    moved, skipped = [], []
    for pp in children:
        if pp.status == target:
            moved.append(pp)
            continue
        try:
            if pp.can_transition_to(target):
                pp.transition_to(target)
            elif allow_via_draft and pp.can_transition_to("draft") and target != "draft":
                pp.transition_to("draft")
                if pp.can_transition_to(target):
                    pp.transition_to(target)
                else:
                    skipped.append(pp)
                    continue
            else:
                skipped.append(pp)
                continue
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
            moved.append(pp)
        except ValueError:
            skipped.append(pp)
    return moved, skipped


# Instagram settings that change what goes out as much as the caption does: a
# feed post turned Story, an invited co-author, the AI label, the Reel cover.
_INSTAGRAM_REVIEWED_SETTINGS = ("post_type", "collaborators", "is_ai_generated", "video_cover_timestamp_ms")


def _base_content_snapshot(post):
    """Reviewable content used to detect edits to an approved post.

    The shared text and each platform's own media (published in place of the
    post's attachments, which already send the post back for review when they
    change), plus each Instagram row's reviewed settings keyed by row.
    Compare snapshots with ``_reviewable_content_changed``, not ``!=``.
    """
    own_media = (
        sorted(
            (str(pp.social_account_id), tuple(pp.media_override_ids))
            for pp in post.platform_posts.exclude(platform_specific_media=None).only(
                "social_account_id", "platform_specific_media"
            )
            if pp.media_override_ids
        )
        if post.pk
        else []
    )
    instagram = {
        pp_id: tuple((key, (extra or {}).get(key)) for key in _INSTAGRAM_REVIEWED_SETTINGS)
        for pp_id, extra in post.platform_posts.filter(
            social_account__platform__in=("instagram", "instagram_login")
        ).values_list("id", "platform_extra")
    }
    text = (post.title, post.caption, post.first_comment, tuple(post.tags or []), tuple(own_media))
    return text, instagram


def _reviewable_content_changed(post, orig):
    """Whether ``post`` no longer matches the ``_base_content_snapshot`` ``orig``.

    Instagram settings count only on rows that existed when ``orig`` was taken:
    adding or removing a channel is not an edit to what was approved, as it
    isn't for the text either.
    """
    if orig is None:
        return False
    orig_text, orig_instagram = orig
    text, instagram = _base_content_snapshot(post)
    if text != orig_text:
        return True
    return any(pp_id in instagram and instagram[pp_id] != settings for pp_id, settings in orig_instagram.items())


def _revert_approved_to_review(post):
    """Option A: editing an approved post's content sends it back for re-approval.

    Silently reverts any ``approved`` children to ``pending_review`` so edited
    content can't publish without a fresh review. (The explicit "Resubmit for
    review" button additionally notifies reviewers; this is the safety net for
    plain saves/autosaves.) Returns the reverted children.
    """
    reverted = []
    for pp in post.platform_posts.all():
        if pp.status == "approved" and pp.can_transition_to("pending_review"):
            pp.transition_to("pending_review")
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
            reverted.append(pp)
    return reverted


def _revert_if_content_changed(post, orig_content):
    """Send approved children back for review when this save changed reviewable content.

    ``orig_content`` is the ``_base_content_snapshot`` taken before the save
    (``None`` for a new post). Returns the reverted children, so a publish
    action in the same save can leave them out instead of scheduling the
    just-edited, no-longer-approved content.
    """
    if not _reviewable_content_changed(post, orig_content):
        return []
    return _revert_approved_to_review(post)


def _without_reverted(post, only, reverted):
    """``only`` (``None`` = every child) minus the children in ``reverted``."""
    if not reverted:
        return only
    reverted_ids = {str(pp.id) for pp in reverted}
    candidates = only if only is not None else [pp.id for pp in post.platform_posts.all()]
    return [pid for pid in candidates if str(pid) not in reverted_ids]


def _platform_status_map(post):
    """Return ``{platform_post_id: status}`` for HTMX response headers."""
    return {str(pp.id): pp.status for pp in post.platform_posts.all()}


def _combine_schedule_dt(workspace, sched_date, sched_time):
    """Combine the composer's date + time inputs into a workspace-tz-aware datetime.

    Returns ``None`` unless both parts are present. Shared by the real
    schedule (``action='schedule'``) and the draft-stage proposed time so both
    interpret the same Schedule Post panel inputs identically.
    """
    if not (sched_date and sched_time):
        return None
    import zoneinfo

    tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
    return datetime.combine(sched_date, sched_time).replace(tzinfo=tz)


def _capture_proposed_publish_at(post, post_id, workspace, form, *, clear_when_blank=True):
    """Set ``post.proposed_publish_at`` from the composer's Schedule Post panel.

    Used by the draft-stage save actions (save draft, submit/resubmit for
    approval) so a proposed time entered in the panel is persisted and shown in
    the drafts/approval lists. Mutates ``post`` in place; the caller persists it.

    A no-op once the post is committed to publishing — ``post.scheduled_at`` is
    set or any child is scheduled/publishing/published — because then the
    date/time inputs reflect the live schedule (pre-filled from ``scheduled_at``)
    and must not be reinterpreted as a proposal.

    ``clear_when_blank`` (default True, for Save Draft where the panel *is* the
    proposed-time editor) clears the proposal when the panel is empty. The
    approval submit/resubmit actions pass False so routing a draft through
    approval with an untouched/absent panel can't silently wipe a proposal an
    agent set via the REST/MCP API.
    """
    already_scheduled = post.scheduled_at is not None or (
        bool(post_id) and post.platform_posts.filter(status__in=["scheduled", "publishing", "published"]).exists()
    )
    if already_scheduled:
        return
    proposed = _combine_schedule_dt(
        workspace,
        form.cleaned_data.get("scheduled_date"),
        form.cleaned_data.get("scheduled_time"),
    )
    if proposed is None and not clear_when_blank:
        return
    post.proposed_publish_at = proposed


@login_required
@require_permission("create_posts")
@require_POST
def save_post(request, workspace_id, post_id=None):
    """Save or update a post (draft, schedule, or publish action)."""
    workspace = _get_workspace(request, workspace_id)
    action = request.POST.get("action", "save_draft")

    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        # Enforce edit permissions: authors can edit their own, others need edit_others_posts
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        # Reject before the form binds, so an already-published post is never
        # mutated in memory. Catches every action, including the ``save_draft``
        # default a POST with no ``action`` falls back to.
        readonly_error = _readonly_rejection(request, post)
        if readonly_error is not None:
            return readonly_error
        _orig_content = _base_content_snapshot(post)
        form = PostForm(request.POST, instance=post)
    else:
        _orig_content = None
        form = PostForm(request.POST)

    # Before anything is saved: a refused schedule must not half-apply.
    approval_error = _approval_gate_rejection(request, workspace, post_id, action)
    if approval_error is not None:
        return approval_error

    if not form.is_valid():
        return JsonResponse({"errors": form.errors}, status=400)

    post = form.save(commit=False)
    post.workspace = workspace
    if not post_id:
        post.author = request.user

    pinterest_board_error = _validate_pinterest_board_selection(request, post, workspace)
    if pinterest_board_error is not None:
        return pinterest_board_error

    collaborators_error_response = _validate_instagram_collaborators(request, workspace)
    if collaborators_error_response is not None:
        return collaborators_error_response

    media_error = _validate_required_media(request, post, workspace, action)
    if media_error is None and action not in _PUBLISH_COMMITTING_ACTIONS:
        media_error = _scheduled_override_blocker(request, post, workspace)
    if media_error is not None:
        return media_error

    # Handle action — note that Post itself no longer carries an editorial
    # status: every transition below operates on the PlatformPost children,
    # which is why we sync those before/after running it.
    pending_target = None  # what to transition existing children to after sync
    initial_status = "draft"  # default status for newly created PlatformPosts

    if action == "schedule":
        aware_dt = _combine_schedule_dt(
            workspace,
            form.cleaned_data.get("scheduled_date"),
            form.cleaned_data.get("scheduled_time"),
        )
        if aware_dt:
            if aware_dt <= timezone.now():
                return JsonResponse(
                    {"errors": {"schedule": "Scheduled time must be in the future."}},
                    status=400,
                )
            post.scheduled_at = aware_dt
            # A committed schedule supersedes any draft-stage proposal.
            post.proposed_publish_at = None
            # Propagate the manually chosen time to every PlatformPost so all
            # selected platforms publish at the same moment.
            post._schedule_propagate_dt = aware_dt  # handled after post.save()
            pending_target = "scheduled"
            initial_status = "scheduled"
        else:
            return JsonResponse({"errors": {"schedule": "Date and time required."}}, status=400)
    elif action == "publish_now":
        # Server-side permission check - only roles with publish_directly can bypass approval
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if not perms.get("publish_directly", False):
            raise PermissionDenied("You do not have permission to publish directly.")
        now_dt = timezone.now()
        post.scheduled_at = now_dt
        post.proposed_publish_at = None
        post._schedule_propagate_dt = now_dt  # handled after post.save()
        pending_target = "scheduled"
        initial_status = "scheduled"
    elif action == "add_to_queue":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queue_id = request.POST.get("queue_id")
        queues = _resolve_queues_for_post(queue_id, workspace, request.POST)
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        # Queueing assigns real per-platform slots below — drop any proposal.
        post.proposed_publish_at = None
        post.save()
        # Ensure PlatformPost rows exist for every selected account before the
        # queue service writes per-platform scheduled_at values.
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        # Edited approved content goes back for review before any slot is
        # written, as it does for Schedule / Publish Now below.
        reverted = _revert_if_content_changed(post, _orig_content)
        reverted_accounts = {pp.social_account_id for pp in reverted}
        queues = [q for q in queues if q.social_account_id not in reverted_accounts]
        # "Next Available" always places the post in the queue's soonest open
        # slot. It deliberately ignores the Schedule-panel date/time: those
        # inputs are prefilled from the post's own scheduled_at/proposed time
        # when editing, and treating them as a floor would push the post past
        # the true next slot.
        try:
            # One transaction across every queue: if a later queue is full, the
            # earlier queues' slot writes roll back instead of leaving a child
            # half-queued.
            with transaction.atomic():
                for q in queues:
                    add_to_queue(post, q)
                # Transition every child whose scheduled_at was filled in.
                _transition_post_children(
                    post, "scheduled", only=_without_reverted(post, _scoped_platform_post_ids(request, post), reverted)
                )
        except QueueFullError:
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        _save_version(post, request.user)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "add_to_queue_priority":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queue_id = request.POST.get("queue_id")
        queues = _resolve_queues_for_post(queue_id, workspace, request.POST)
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        # Queueing assigns real per-platform slots below — drop any proposal.
        post.proposed_publish_at = None
        post.save()
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        # Edited approved content goes back for review first (see add_to_queue above).
        reverted = _revert_if_content_changed(post, _orig_content)
        reverted_accounts = {pp.social_account_id for pp in reverted}
        queues = [q for q in queues if q.social_account_id not in reverted_accounts]
        try:
            # One transaction across every queue (see add_to_queue above).
            with transaction.atomic():
                for q in queues:
                    add_to_queue(post, q, priority=True)
                _transition_post_children(
                    post, "scheduled", only=_without_reverted(post, _scoped_platform_post_ids(request, post), reverted)
                )
        except QueueFullError:
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        _save_version(post, request.user)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "submit_for_approval":
        # Save post first so it has a PK, then delegate to approval service
        _capture_proposed_publish_at(post, post_id, workspace, form, clear_when_blank=False)
        post.save()
        # Sync platform posts before submitting
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        _save_version(post, request.user)
        from apps.approvals.services import submit_for_review

        submit_for_review(post, request.user, workspace)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "resubmit_for_approval":
        # Resubmit after changes requested or rejection
        _capture_proposed_publish_at(post, post_id, workspace, form, clear_when_blank=False)
        post.save()
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        _save_version(post, request.user)
        from apps.approvals.services import resubmit_post

        resubmit_post(post, request.user, workspace)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "save_draft":
        # The Schedule Post panel doubles as the proposed-time picker for a
        # draft; capture it (or clear it when blank) before the save below.
        _capture_proposed_publish_at(post, post_id, workspace, form)
    # Fall through (save_draft / unknown action): persist below; existing
    # children are left as-is, new children default to draft via initial_status.

    post.save()

    # Attach pending session media for new posts
    if not post_id:
        from apps.media_library.models import MediaAsset as _MediaAsset

        session_key = f"pending_media_{workspace.id}"
        pending_ids = request.session.get(session_key, [])
        if pending_ids:
            for idx, asset_id in enumerate(pending_ids):
                try:
                    asset = _MediaAsset.objects.get(id=asset_id, workspace=workspace)
                    PostMedia.objects.get_or_create(
                        post=post,
                        media_asset=asset,
                        defaults={"position": idx},
                    )
                except _MediaAsset.DoesNotExist:
                    continue
            del request.session[session_key]

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, post.tags)

    # Handle recurring post creation
    make_recurring = request.POST.get("make_recurring")
    if make_recurring and action == "schedule" and post.scheduled_at:
        from apps.calendar.models import RecurrenceRule

        frequency = request.POST.get("recurrence_frequency", "weekly")
        interval_str = request.POST.get("recurrence_interval", "1")
        end_date_str = request.POST.get("recurrence_end_date", "")
        try:
            interval_val = int(interval_str)
        except (ValueError, TypeError):
            interval_val = 1
        end_date_val = None
        if end_date_str:
            try:
                from datetime import date as date_cls

                end_date_val = date_cls.fromisoformat(end_date_str)
            except (ValueError, TypeError):
                pass
        RecurrenceRule.objects.update_or_create(
            post=post,
            defaults={
                "frequency": frequency,
                "interval": interval_val,
                "end_date": end_date_val,
                "is_active": True,
            },
        )

    # Sync platform posts (newly-created rows inherit ``initial_status`` for
    # this action — e.g. "scheduled" for schedule/publish_now, "draft" for
    # save_draft).
    _sync_platform_posts(request, post, workspace, initial_status=initial_status)

    # Propagate manually-chosen schedule/publish_now datetimes to every
    # PlatformPost now that they exist — except published/publishing rows
    # (their schedule is history) and, in scoped mode, siblings outside the
    # ``?account=`` scope.
    scoped_ids = _scoped_platform_post_ids(request, post)
    propagate_dt = getattr(post, "_schedule_propagate_dt", None)
    if propagate_dt is not None:
        propagate_qs = post.platform_posts.exclude(status__in=PlatformPost.PROTECTED_STATUSES)
        if scoped_ids is not None:
            propagate_qs = propagate_qs.filter(id__in=scoped_ids)
        propagate_qs.update(scheduled_at=propagate_dt)

    # Option A: editing an approved post's reviewable content sends it back for
    # re-approval so edits can't publish un-reviewed. Run this BEFORE applying any
    # publish target — otherwise a schedule/publish_now in the *same* save would
    # push the just-edited (no-longer-approved) content straight to scheduled.
    # Only ``approved`` children are reverted; anything else is a no-op.
    reverted = _revert_if_content_changed(post, _orig_content)

    # Move existing children to the requested target state (no-op for save_draft —
    # children that are already mid-workflow stay put). Children just reverted for
    # re-review are excluded so a same-save publish action can't drag them back
    # out of review.
    if pending_target:
        _transition_post_children(post, pending_target, only=_without_reverted(post, scoped_ids, reverted))

    # Save version
    _save_version(post, request.user)

    # Return appropriate response
    if request.htmx:
        return HttpResponse(
            status=204,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "postSaved": {
                            "postId": str(post.id),
                            "status": post.status,
                        }
                    }
                ),
                "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
            },
        )

    return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)


# Outcomes the publisher records, never editorial choices. A hand-set
# ``published`` stamps ``published_at`` on a post no platform ever received.
_PUBLISHER_ONLY_TARGETS = frozenset({"published", "failed"})


def _sync_parent_schedule(post):
    """Re-derive ``Post.scheduled_at`` unless a committed child still leans on it.

    A scheduled or publishing child with a null ``scheduled_at`` (the chip used
    to commit them that way) publishes at the parent's time through the
    publisher's ``Coalesce(scheduled_at, post__scheduled_at)`` fallback;
    re-deriving the parent from the other children's times would move or clear
    it under that child.
    """
    from .services import sync_post_scheduled_at

    leaning_on_parent = post.platform_posts.filter(
        status__in=("scheduled", "publishing"), scheduled_at__isnull=True
    ).exists()
    if not leaning_on_parent:
        sync_post_scheduled_at(post)


def _unschedule_drafted_child(pp):
    """Persist a child just moved to draft, and take it off the schedule.

    A bare status save left the draft on the calendar at its old time and still
    holding its queue slot. Clears the child's ``scheduled_at`` and drops its
    QueueEntry, as the service's draft path does, then re-derives the parent's
    time (see ``_sync_parent_schedule``). When that leaves the post with no
    committed time, the one it was meant to go out at is kept as the draft-stage
    proposal, so scheduling the child again restores it instead of committing a
    row the publisher can never pick up.
    """
    from apps.calendar.models import QueueEntry

    post = pp.post
    previous_time = pp.scheduled_at or post.scheduled_at
    pp.scheduled_at = None
    with transaction.atomic():
        pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
        QueueEntry.objects.filter(post=post, queue__social_account=pp.social_account).delete()
        _sync_parent_schedule(post)
        if post.scheduled_at is None and post.proposed_publish_at is None and previous_time is not None:
            post.proposed_publish_at = previous_time
            post.save(update_fields=["proposed_publish_at", "updated_at"])


@login_required
@require_permission("create_posts")
@require_POST
def transition_platform_post(request, workspace_id, post_id, platform_post_id):
    """Transition a single PlatformPost to a target editorial status.

    Used by the composer's per-account chip menu so the user can take a single
    social account in/out of draft, schedule, etc. without affecting siblings.
    Permission rules mirror save_post: the caller must be able to edit the post
    at all, ``approve_posts`` is required for any approval-stage target, and
    ``publish_directly`` for scheduled.
    """
    workspace = _get_workspace(request, workspace_id)
    pp = get_object_or_404(
        PlatformPost.objects.select_related("post", "social_account"),
        id=platform_post_id,
        post_id=post_id,
        post__workspace=workspace,
    )
    require_post_edit(request, pp.post)
    target = (request.POST.get("target_status") or "").strip()
    if not target:
        return JsonResponse({"error": "target_status required"}, status=400)
    if target in _PUBLISHER_ONLY_TARGETS:
        return JsonResponse({"error": f"A post can't be marked {target} by hand."}, status=400)

    perms = membership_permissions(request)
    approval_states = {"approved", "pending_review", "pending_client", "changes_requested", "rejected"}
    if target in ("scheduled", "publishing") and not perms.get("publish_directly", False):
        raise PermissionDenied("You do not have permission to schedule this post.")
    if target in approval_states and not perms.get("approve_posts", False) and target != "pending_review":
        raise PermissionDenied("You do not have permission to make approval decisions.")

    if pp.status == target:
        return JsonResponse({"ok": True, "status": pp.status, "noop": True})

    if target in ("scheduled", "publishing"):
        # A draft has not been through review. Where the workspace requires
        # approval, committing one straight to the publisher would skip it —
        # the same gate the REST /schedule route applies via the service.
        # ``approved`` (and a ``failed`` retry, which got there via publishing)
        # has passed the gate already.
        if pp.status == "draft":
            try:
                _require_approval_gate_passes(workspace)
            except ValueError as exc:
                return JsonResponse({"error": str(exc)}, status=400)
        # save_post's own checks never see this endpoint: it moves one row
        # straight to the publisher, so a failed image-only TikTok row could
        # otherwise be "retried" into the same failure.
        try:
            require_publishable(pp)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    if target == "draft":
        try:
            pp.transition_to("draft")
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        _unschedule_drafted_child(pp)
        return JsonResponse({"ok": True, "status": pp.status, "platform_post_id": str(pp.id)})

    publish_at = None
    if target == "scheduled":
        # The publisher only picks a scheduled row whose own time, or else the
        # parent's, is due; one with neither is never published. Take the
        # child's time, then the post's, then the draft-stage proposal (which
        # is where a chip-drafted child's time is kept). A failed row with no
        # time is a retry, so it goes now.
        publish_at = pp.scheduled_at or pp.post.scheduled_at or pp.post.proposed_publish_at
        if publish_at is None and pp.status == "failed":
            publish_at = timezone.now()
        if publish_at is None:
            return JsonResponse(
                {"error": "Pick a publish time in the composer before scheduling this post."}, status=400
            )

    try:
        pp.transition_to(target)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    update_fields = [*PlatformPost.TRANSITION_FIELDS, "updated_at"]
    if publish_at is not None and pp.scheduled_at is None:
        # Pin the time on the child instead of leaning on the parent's.
        pp.scheduled_at = publish_at
        update_fields.append("scheduled_at")
    with transaction.atomic():
        pp.save(update_fields=update_fields)
        if target == "scheduled":
            # Also drops the now-obsolete proposal once a committed time exists.
            _sync_parent_schedule(pp.post)
        # Committing a child to publishing obsoletes any draft-stage proposal.
        if pp.post.proposed_publish_at is not None:
            pp.post.proposed_publish_at = None
            pp.post.save(update_fields=["proposed_publish_at", "updated_at"])
    return JsonResponse({"ok": True, "status": pp.status, "platform_post_id": str(pp.id)})


# Statuses whose per-platform media an autosave may write: not yet in review or
# scheduled, so a change needs no re-approval or media check.
_AUTOSAVE_MEDIA_STATUSES = frozenset({"draft", "changes_requested", "rejected"})


@login_required
@require_permission("create_posts")
@require_POST
def autosave(request, workspace_id, post_id=None):
    """Auto-save endpoint called every 30 seconds via HTMX.

    On first save for a new post (no post_id), creates the draft and returns
    an HX-Trigger with the new post ID so the client can switch the autosave
    URL to the edit endpoint, preventing duplicate drafts on subsequent ticks.
    """
    workspace = _get_workspace(request, workspace_id)

    is_new = False
    orig_content = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        # Enforce edit permissions on existing posts
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        # A published post is read-only: silently stop saving rather than
        # overwriting live content every 30 seconds. This returns 200 with the
        # indicator markup on purpose — the response swaps into #autosave-status,
        # so a 4xx here would fire the global error toast on every tick.
        if _is_readonly_write(request, post):
            return HttpResponse('<span class="text-xs text-gray-400">Read-only — not saved</span>')
        orig_content = _base_content_snapshot(post)
    else:
        # Check if a previous autosave already created a draft for this session
        # by looking for the post_id passed from the client
        client_post_id = request.POST.get("_autosave_post_id", "").strip()
        if client_post_id:
            try:
                post = Post.objects.get(id=client_post_id, workspace=workspace)
            except Post.DoesNotExist:
                post = Post(workspace=workspace, author=request.user)
                is_new = True
        else:
            post = Post(workspace=workspace, author=request.user)
            is_new = True

    post.title = request.POST.get("title", "")
    post.caption = request.POST.get("caption", "")
    post.first_comment = request.POST.get("first_comment", "")
    post.internal_notes = request.POST.get("internal_notes", "")

    post.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    post.save()

    # Attach pending session media when creating a new post
    if is_new:
        from apps.media_library.models import MediaAsset

        session_key = f"pending_media_{workspace.id}"
        pending_ids = request.session.get(session_key, [])
        if pending_ids:
            for idx, asset_id in enumerate(pending_ids):
                try:
                    asset = MediaAsset.objects.get(id=asset_id, workspace=workspace)
                    PostMedia.objects.get_or_create(
                        post=post,
                        media_asset=asset,
                        defaults={"position": idx},
                    )
                except MediaAsset.DoesNotExist:
                    continue
            del request.session[session_key]

    # Sync platform selections
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    _remove_deselected_platform_posts(request, post, selected_ids)
    for acc_id in selected_ids:
        pp, _created = PlatformPost.objects.get_or_create(
            post=post,
            social_account_id=acc_id,
        )
        # A draft's own media is kept like its text, through the same panel
        # marker as the full save. Rows further along wait for that save, which
        # checks the media (scheduled) or the review (approved) first.
        if pp.status in _AUTOSAVE_MEDIA_STATUSES:
            override_assets = _posted_media_override(request, acc_id, workspace)
            override_ids = [str(asset.id) for asset in override_assets or []] or None
            if override_assets is not None and override_ids != pp.platform_specific_media:
                pp.platform_specific_media = override_ids
                pp.save(update_fields=["platform_specific_media", "updated_at"])

    # Instagram's settings go through the save's own rules here too: they decide
    # whether the post goes out as a Story at all, so an autosave that said
    # "Saved" while dropping them could publish a different format than shown.
    # Published or publishing rows are history and stay as they went out.
    instagram_rows = post.platform_posts.filter(
        social_account_id__in=selected_ids,
        social_account__platform__in=("instagram", "instagram_login"),
    ).exclude(status__in=PlatformPost.PROTECTED_STATUSES)
    for pp in instagram_rows:
        before = pp.platform_extra
        _apply_instagram_settings(request, post, pp)
        if pp.platform_extra != before:
            pp.save(update_fields=["platform_extra", "updated_at"])

    # Option A: an autosave that changed an approved post's content reverts it to
    # pending_review so edited content can't publish without a fresh review.
    if _reviewable_content_changed(post, orig_content):
        _revert_approved_to_review(post)

    return HttpResponse(
        f'<span class="text-xs text-gray-400">Saved {timezone.now().strftime("%H:%M")}</span>',
        headers={"HX-Trigger": json.dumps({"autosaved": {"postId": str(post.id), "isNew": is_new}})},
    )


@login_required
@require_permission("create_posts")
@require_POST
def preview(request, workspace_id):
    """Live preview endpoint - renders platform-specific preview from form state.

    Called via HTMX with debounced POST from the composer.
    Stateless - no DB queries except social account and media lookups.
    """
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "")
    caption = request.POST.get("caption", "")
    first_comment = request.POST.get("first_comment", "")
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))

    # The post's media: its attachments once saved, else the session's pending uploads.
    media_items = []
    post_id_str = request.POST.get("_autosave_post_id", "")
    if post_id_str:
        try:
            post_obj = Post.objects.get(id=post_id_str, workspace=workspace)
            for att in post_obj.media_attachments.select_related("media_asset").all():
                media_items.append(_preview_media_item(att.media_asset))
        except (Post.DoesNotExist, ValidationError, ValueError):
            pass

    if not media_items:
        session_key = f"pending_media_{workspace.id}"
        pending_ids = request.session.get(session_key, [])
        if pending_ids:
            for asset in MediaAsset.objects.filter(id__in=pending_ids, workspace=workspace):
                media_items.append(_preview_media_item(asset))

    # Build preview data per platform
    previews = []
    if selected_ids:
        accounts = SocialAccount.objects.filter(
            id__in=selected_ids,
            workspace=workspace,
        ).order_by("platform")
        for account in accounts:
            override_title_key = f"override_title_{account.id}"
            override_key = f"override_caption_{account.id}"
            effective_title = request.POST.get(override_title_key, "") or title
            effective_caption = request.POST.get(override_key, "") or caption
            char_limit = account.char_limit
            # Counted after escaping, so the badge matches what gets published.
            char_count = account.caption_wire_length(effective_caption)
            field_config = account.field_config
            override_assets = _posted_media_override(request, account.id, workspace)
            # This account's own media when it has some, else the post's.
            account_media = [_preview_media_item(a) for a in override_assets] if override_assets else media_items
            # An Instagram Story takes exactly one image or video, as the save
            # enforces; with anything else the choice is dropped and the post
            # previews as a feed post, Reel or carousel. Judged on what this
            # account publishes, so its own media decides.
            is_story = (
                account.platform in ("instagram", "instagram_login")
                and request.POST.get(f"instagram_post_type_{account.id}") == "story"
                and len(account_media) == 1
                and account_media[0]["media_type"] in ("image", "video")
            )
            previews.append(
                {
                    "account": account,
                    "title": effective_title,
                    "caption": effective_caption,
                    "first_comment": first_comment,
                    "char_count": char_count,
                    "char_limit": char_limit,
                    "is_over_limit": char_count > char_limit,
                    "truncated_caption": effective_caption[:char_limit]
                    if len(effective_caption) > char_limit
                    else effective_caption,
                    "needs_title": field_config["needs_title"],
                    "media_items": account_media,
                    "has_media_override": bool(override_assets),
                    "is_story": is_story,
                }
            )

    return render(
        request,
        "composer/partials/preview_panel.html",
        {
            "previews": previews,
            "workspace": workspace,
            "media_items": media_items,
        },
    )


@login_required
@require_GET
def media_picker(request, workspace_id, post_id=None):
    """Modal picker for selecting media from the library."""
    workspace = _get_workspace(request, workspace_id)
    from apps.media_library.models import MediaAsset

    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)

    assets = MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).order_by(
        "-created_at"
    )[:50]
    return render(
        request,
        "composer/partials/media_picker.html",
        {
            "assets": assets,
            "workspace": workspace,
            "post": post,
        },
    )


@login_required
@require_GET
def thumbnail_picker(request, workspace_id):
    """Modal picker for selecting an image asset as a YouTube thumbnail.

    Image-only, selection dispatches a client-side event; does not attach
    anything server-side.
    """
    workspace = _get_workspace(request, workspace_id)
    from apps.media_library.models import MediaAsset

    assets = (
        MediaAsset.objects.for_workspace(workspace.id)
        .filter(media_type=MediaAsset.MediaType.IMAGE)
        .order_by("-created_at")[:50]
    )
    return render(
        request,
        "composer/partials/thumbnail_picker.html",
        {"assets": assets, "workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def thumbnail_upload(request, workspace_id):
    """Upload an image from the local machine to the media library and return
    its id + URL so the composer can wire it as a YouTube thumbnail.

    Image-only. Returns JSON with asset_id, url, filename.
    """
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file, images_only=True)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)

    url = ""
    if asset.thumbnail:
        url = asset.thumbnail.url
    elif asset.file:
        url = asset.file.url

    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "url": url,
            "filename": asset.filename,
        }
    )


@login_required
@require_GET
def override_media_picker(request, workspace_id):
    """Library picker for one account's own media (images, GIFs and videos).

    Selecting an asset dispatches a client-side event; nothing is attached to
    the post server-side. Offers the same assets as the post's media picker.
    """
    workspace = _get_workspace(request, workspace_id)
    assets = (
        MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id)
        .filter(media_type__in=[MediaAsset.MediaType.IMAGE, MediaAsset.MediaType.GIF, MediaAsset.MediaType.VIDEO])
        .order_by("-created_at")[:50]
    )
    return render(
        request,
        "composer/partials/override_media_picker.html",
        {"assets": assets, "workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def override_media_upload(request, workspace_id):
    """Upload an image or video to the library for one account's own media.

    Unlike ``upload_media`` it attaches nothing to the post: the composer adds
    the returned asset to that account's override. Returns the same item shape
    the composer's preview uses.
    """
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)
    if sniff_mime(uploaded_file) not in ALLOWED_MIME_TYPES["image"] + ALLOWED_MIME_TYPES["video"]:
        return JsonResponse({"error": "Only image and video files can be used here"}, status=400)
    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    asset.refresh_from_db()
    return JsonResponse(_preview_media_item(asset))


_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# Response chunk size for streamed media. Matches _RangeFileIterator's default
# so the local and object-storage paths behave alike.
_STREAM_CHUNK_SIZE = 64 * 1024


def _iter_and_close(body, chunk_size=_STREAM_CHUNK_SIZE):
    """Yield an object-storage body's chunks, closing it however iteration ends.

    botocore's ``StreamingBody.iter_chunks`` is a bare ``while True: yield``
    with no ``try/finally``, and Django only registers *this* generator's
    ``close`` on the response — so closing the response unwinds the generator
    without ever calling ``StreamingBody.close()``, and the underlying urllib3
    connection is never returned to the pool. A seeking ``<video>`` aborts range
    requests constantly, which is exactly how a pool of 10 runs dry.
    """
    try:
        yield from body.iter_chunks(chunk_size)
    finally:
        with contextlib.suppress(Exception):
            body.close()


# Frame-picker filmstrips are derived from immutable bytes, so this only bounds
# how long a cache entry squats on memory, not how stale it can get.
FILMSTRIP_CACHE_SECONDS = 60 * 60


class _RangeFileIterator:
    """Iterate a bounded byte window of an already-positioned file handle."""

    def __init__(self, file_handle, remaining, chunk_size=64 * 1024):
        self.file_handle = file_handle
        self.remaining = remaining
        self.chunk_size = chunk_size

    def __iter__(self):
        return self

    def __next__(self):
        if self.remaining <= 0:
            raise StopIteration
        data = self.file_handle.read(min(self.chunk_size, self.remaining))
        if not data:
            raise StopIteration
        self.remaining -= len(data)
        return data

    def close(self):
        if hasattr(self.file_handle, "close"):
            self.file_handle.close()


@login_required
@require_GET
def media_stream(request, workspace_id, asset_id):
    """Stream a media asset through the app's own origin, with Range support.

    The composer's frame picker draws video frames onto a canvas, which the
    browser only allows for same-origin (or CORS-approved) media. Object
    storage like S3/R2 serves signed URLs from another origin, usually
    without CORS headers, so the raw file URL would taint the canvas.

    Byte-range requests matter here: without them the browser can't seek a
    <video> beyond what it has buffered (the scrubber and filmstrip clicks
    silently do nothing) and has to download the whole file up front.
    """
    workspace = _get_workspace(request, workspace_id)

    from apps.media_library.models import MediaAsset

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )
    if not asset.file:
        raise Http404
    from apps.media_library.storage import is_s3_backend, open_object_range

    # On object storage, ask for exactly the window the browser asked for.
    # Opening the FieldFile instead would pull the ENTIRE video down before
    # serving a 64 KiB slice — and a seeking <video> issues many such requests,
    # which is how one frame-picker session could exhaust a web dyno.
    remote = is_s3_backend()

    # The DB row can outlive the stored object (lifecycle rule, manual S3
    # deletion); opening/stat-ing it then raises a backend error rather than
    # returning an empty FieldFile, so map that to 404 instead of a 500.
    try:
        size = asset.file.size
        file_handle = None if remote else asset.file.open("rb")
    except Exception:  # noqa: BLE001 - storage backends raise varied errors (OSError, botocore ClientError)
        raise Http404 from None

    content_type = asset.mime_type or "application/octet-stream"
    range_match = _RANGE_HEADER_RE.match(request.headers.get("Range", ""))

    try:
        if range_match and size:
            start_str, end_str = range_match.groups()
            if not start_str:
                # Suffix range: the last N bytes.
                length = min(int(end_str or 0), size)
                start = size - length
                end = size - 1
            else:
                start = int(start_str)
                end = min(int(end_str), size - 1) if end_str else size - 1
            if start >= size or start > end:
                if file_handle is not None:
                    file_handle.close()
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
                return response
            if remote:
                body = open_object_range(asset.file.name, start, end)
                response = StreamingHttpResponse(
                    _iter_and_close(body),
                    status=206,
                    content_type=content_type,
                )
            else:
                file_handle.seek(start)
                response = StreamingHttpResponse(
                    _RangeFileIterator(file_handle, end - start + 1),
                    status=206,
                    content_type=content_type,
                )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        elif remote:
            body = open_object_range(asset.file.name)
            response = StreamingHttpResponse(
                _iter_and_close(body),
                content_type=content_type,
            )
            response["Content-Length"] = str(size)
        else:
            response = FileResponse(file_handle, content_type=content_type)
    except FileNotFoundError:
        # Only a vanished object is a 404. Any other exception here is a bug in
        # the range arithmetic or the response construction, and swallowing it
        # as a 404 would hide it from the logs while the frame picker silently
        # did nothing.
        if file_handle is not None:
            file_handle.close()
        raise Http404 from None
    except Exception:
        if file_handle is not None:
            file_handle.close()
        logger.exception("media_stream failed for asset %s", asset.pk)
        raise

    response["Accept-Ranges"] = "bytes"
    # Asset files are immutable per id - let the browser cache the stream so
    # reopening the frame picker doesn't re-download the whole video.
    response["Cache-Control"] = "private, max-age=3600"
    return response


@login_required
@require_GET
def media_filmstrip(request, workspace_id, asset_id):
    """Return evenly-spaced thumbnail frames for the frame-picker filmstrip.

    Extracted server-side with ffmpeg, which seeks each frame via byte ranges
    instead of making the browser download (and decode) most of the video to
    build the strip client-side.
    """
    workspace = _get_workspace(request, workspace_id)

    import os
    import tempfile

    from apps.media_library.models import MediaAsset
    from apps.media_library.services import extract_video_frames, extract_video_metadata
    from apps.media_library.storage import download_to_path

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )
    if asset.media_type != MediaAsset.MediaType.VIDEO or not asset.file:
        raise Http404

    # An asset's bytes never change once stored, so the strip for a given id is
    # fixed. Worth caching: building it costs a full download plus eight ffmpeg
    # runs inside a single web request, and the picker gets reopened a lot.
    # Its own bounded alias, not the shared default cache: these entries are
    # base64 JPEGs, big enough that 300 of them would be a memory problem of
    # exactly the kind this endpoint was changed to avoid.
    filmstrip_cache = caches["filmstrip"]
    cache_key = f"composer:filmstrip:{asset.pk}"
    cached = filmstrip_cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    # Mirror media_library's video pipeline: pull the file to one local temp
    # file, then run all the ffmpeg seeks against it. Extracting each frame
    # straight from the (remote) signed URL re-opens the connection and
    # re-reads the moov atom every time - on R2 that was ~1.5s per frame.
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{asset.file_extension}", delete=False) as tmp:
            tmp_path = tmp.name
        download_to_path(asset.file, tmp_path)
    except Exception:  # noqa: BLE001 - storage backends raise varied errors when the object is gone
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise Http404 from None

    try:
        duration = asset.duration or extract_video_metadata(tmp_path).get("duration_seconds") or 0
        if not duration:
            return JsonResponse({"error": "Could not read video duration."}, status=502)

        count = 8
        timestamps = [round(duration * (i + 0.5) / count, 3) for i in range(count)]
        jpegs = extract_video_frames(tmp_path, timestamps, width=160)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)

    frames = [
        {"time": t, "dataUrl": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}
        for t, jpg in zip(timestamps, jpegs, strict=False)
        if jpg
    ]
    if not frames:
        return JsonResponse({"error": "Could not extract frames."}, status=502)
    payload = {"frames": frames, "duration": duration}
    filmstrip_cache.set(cache_key, payload, FILMSTRIP_CACHE_SECONDS)
    return JsonResponse(payload)


UNSPLASH_API_BASE = "https://api.unsplash.com"
UNSPLASH_IMAGE_HOST = "https://images.unsplash.com/"
UNSPLASH_NOT_CONFIGURED = (
    "Unsplash is not configured. Add UNSPLASH_ACCESS_KEY to your environment to enable stock-photo search."
)
UNSPLASH_MAX_IMPORT = 10
UNSPLASH_MAX_IMAGE_BYTES = 15 * 1024 * 1024


def _as_str(value):
    """Coerce an external/client JSON field to a string.

    Client- and Unsplash-supplied payloads can carry ``null`` (or numbers)
    where we expect a URL/text, so guard before ``.startswith()`` or feeding
    a model's non-null string column - otherwise an ``AttributeError`` (or
    IntegrityError) turns a should-fail-gracefully path into a 500.
    """
    return value if isinstance(value, str) else ""


@login_required
@require_GET
def unsplash_search(request, workspace_id):
    """Proxy an Unsplash photo search so the API key stays server-side.

    Returns results trimmed to what the composer modal needs. Grid images are
    hotlinked from the Unsplash CDN per their API guidelines.
    """
    _get_workspace(request, workspace_id)

    if not settings.UNSPLASH_ACCESS_KEY:
        return JsonResponse({"error": UNSPLASH_NOT_CONFIGURED}, status=503)

    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse({"error": "Missing search query"}, status=400)

    try:
        resp = httpx.get(
            f"{UNSPLASH_API_BASE}/search/photos",
            params={"query": query, "page": 1, "per_page": 24},
            headers={
                "Authorization": f"Client-ID {settings.UNSPLASH_ACCESS_KEY}",
                "Accept-Version": "v1",
            },
            timeout=10.0,
        )
    except httpx.RequestError:
        return JsonResponse({"error": "Could not reach Unsplash. Try again."}, status=502)

    if resp.status_code in (401, 403):
        return JsonResponse({"error": "Unsplash rejected the API key. Check UNSPLASH_ACCESS_KEY."}, status=502)
    if resp.status_code == 429:
        return JsonResponse({"error": "Unsplash rate limit reached. Try again in a few minutes."}, status=429)
    if resp.status_code != 200:
        return JsonResponse({"error": "Unsplash search failed. Try again."}, status=502)

    # A 200 with a malformed body or an unexpected result shape (e.g. a bare
    # list or null instead of an object) must surface as a friendly 502, not
    # an unhandled 500.
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected Unsplash response shape")
        results = [
            {
                "id": p["id"],
                "thumb": p["urls"]["small"],
                "full": p["urls"]["regular"],
                "width": p.get("width"),
                "height": p.get("height"),
                "color": p.get("color"),
                "alt": p.get("alt_description") or p.get("description") or "",
                "photographer": p["user"]["name"],
                "photographer_url": p["user"]["links"]["html"],
                "photo_url": p["links"]["html"],
                "download_location": p["links"]["download_location"],
            }
            for p in data.get("results", [])
        ]
        total = data.get("total", 0)
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({"error": "Unexpected response from Unsplash. Try again."}, status=502)
    return JsonResponse({"results": results, "total": total})


@login_required
@require_permission("create_posts")
@require_permission("upload_media")
@require_POST
def unsplash_import(request, workspace_id, post_id=None):
    """Download selected Unsplash photos server-side and attach them as media.

    Mirrors upload_media: attaches to the post when post_id is given, else
    queues in the pending-media session. Hits each photo's download_location
    first, as Unsplash's guidelines require when a photo is actually used.
    """
    workspace = _get_workspace(request, workspace_id)

    if not settings.UNSPLASH_ACCESS_KEY:
        return JsonResponse({"error": UNSPLASH_NOT_CONFIGURED}, status=503)

    try:
        payload = json.loads(request.body)
        photos = payload["photos"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request body"}, status=400)

    if not isinstance(photos, list) or not photos:
        return JsonResponse({"error": "No photos selected"}, status=400)
    if len(photos) > UNSPLASH_MAX_IMPORT:
        return JsonResponse({"error": f"Select at most {UNSPLASH_MAX_IMPORT} photos per import."}, status=400)

    from django.core.files.base import ContentFile

    from apps.media_library.models import MediaAsset
    from apps.media_library.quotas import StorageQuotaExceededError, enforce_storage_quota

    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        require_post_edit(request, post)

    auth_headers = {"Authorization": f"Client-ID {settings.UNSPLASH_ACCESS_KEY}"}
    new_assets = []
    attachments = []
    failed = 0
    quota_exceeded = False

    # follow_redirects is OFF: the host allowlist below is only meaningful if a
    # 30x can't bounce the request to an internal address (SSRF). One pooled
    # client reuses connections across the per-photo registration + download.
    with httpx.Client(follow_redirects=False, timeout=30.0) as client:
        for photo in photos:
            if not isinstance(photo, dict):
                failed += 1
                continue
            photo_id = _as_str(photo.get("id")).strip()
            download_location = _as_str(photo.get("download_location"))
            fallback_url = _as_str(photo.get("full"))
            # The client supplies these URLs - only ever fetch from Unsplash hosts.
            if not photo_id or not download_location.startswith(f"{UNSPLASH_API_BASE}/"):
                failed += 1
                continue

            content = None
            content_type = ""
            try:
                # Register the download (required by Unsplash API guidelines);
                # the response carries the actual file URL to fetch. A non-JSON
                # body here must fail this one photo, not the whole request.
                dl_resp = client.get(download_location, headers=auth_headers, timeout=10.0)
                image_url = ""
                if dl_resp.status_code == 200:
                    # A non-JSON or non-object body must fail this one photo,
                    # not 500 the whole request.
                    with contextlib.suppress(ValueError, AttributeError):
                        image_url = _as_str(dl_resp.json().get("url"))
                if not image_url:
                    image_url = fallback_url
                if not image_url.startswith(UNSPLASH_IMAGE_HOST):
                    failed += 1
                    continue

                # Stream and cap the download so a huge (or mis-declared) body
                # can't be buffered whole - reject before exceeding the limit.
                with client.stream("GET", image_url) as img_resp:
                    content_type = img_resp.headers.get("content-type", "")
                    declared = img_resp.headers.get("content-length", "")
                    if (
                        img_resp.status_code != 200
                        or not content_type.startswith("image/")
                        or (declared.isdigit() and int(declared) > UNSPLASH_MAX_IMAGE_BYTES)
                    ):
                        failed += 1
                        continue
                    buf = bytearray()
                    for chunk in img_resp.iter_bytes():
                        buf += chunk
                        if len(buf) > UNSPLASH_MAX_IMAGE_BYTES:
                            break
                    if len(buf) > UNSPLASH_MAX_IMAGE_BYTES:
                        failed += 1
                        continue
                    content = bytes(buf)
            except httpx.HTTPError:
                failed += 1
                continue

            try:
                enforce_storage_quota(workspace.organization, len(content))
            except StorageQuotaExceededError:
                quota_exceeded = True
                break

            filename = f"unsplash-{photo_id}.jpg"
            asset = MediaAsset.objects.create(
                organization=workspace.organization,
                workspace=workspace,
                uploaded_by=request.user,
                file=ContentFile(content, name=filename),
                filename=filename,
                media_type=MediaAsset.MediaType.IMAGE,
                mime_type=content_type,
                file_size=len(content),
                source="unsplash",
                source_url=_as_str(photo.get("photo_url")),
                attribution=f"Photo by {_as_str(photo.get('photographer')) or 'Unknown'} on Unsplash",
                alt_text=_as_str(photo.get("alt")),
            )
            new_assets.append(asset)
            attachment = _attach_asset_for_composer(request, workspace, asset, post)
            if attachment is not None:
                attachments.append(attachment)

    if not new_assets:
        if quota_exceeded:
            return JsonResponse(
                {"error": "Storage quota exceeded. Free up space or upgrade your plan."},
                status=413,
            )
        return JsonResponse({"error": "Could not import the selected photos."}, status=502)

    if post is not None:
        html = render_to_string(
            "composer/partials/media_list.html",
            {"media_attachments": attachments, "post": post, "workspace": workspace},
            request=request,
        )
    else:
        html = render_to_string(
            "composer/partials/media_list_pending.html",
            {"pending_assets": new_assets, "workspace": workspace},
            request=request,
        )

    return JsonResponse(
        {
            "html": html,
            "assets": [{"id": str(a.id), "url": a.file.url} for a in new_assets],
            "failed": failed,
        }
    )


@login_required
@require_GET
def pinterest_boards(request, workspace_id, account_id):
    """Fetch Pinterest boards for board selection in the composer."""
    workspace = _get_workspace(request, workspace_id)
    account = get_object_or_404(SocialAccount, id=account_id, workspace=workspace, platform="pinterest")

    from apps.credentials.models import resolve_platform_credentials
    from providers import get_provider

    # .env is dominant; admin-entered org credentials are the fallback.
    credentials = resolve_platform_credentials("pinterest", workspace.organization_id)

    provider = get_provider("pinterest", credentials)

    # Refresh token if expiring
    access_token = account.oauth_access_token
    if account.token_expires_at and account.is_token_expiring_soon:
        try:
            access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception:
            return JsonResponse({"error": "Token refresh failed"}, status=502)

    try:
        boards = provider.get_boards(access_token)
    except Exception:
        return JsonResponse({"error": "Failed to fetch boards"}, status=502)

    return JsonResponse({"boards": [{"id": b.get("id"), "name": b.get("name")} for b in boards]})


@login_required
@require_GET
def tiktok_creator_info(request, workspace_id, account_id):
    """Fetch TikTok creator info for the composer's TikTok settings panel.

    TikTok's integration guidelines require querying this fresh before each
    post: the allowed privacy levels depend on the app's audit status and the
    creator's account settings.
    """
    workspace = _get_workspace(request, workspace_id)
    account = get_object_or_404(SocialAccount, id=account_id, workspace=workspace, platform="tiktok")

    from apps.credentials.models import resolve_platform_credentials
    from providers import get_provider

    credentials = resolve_platform_credentials("tiktok", workspace.organization_id)
    provider = get_provider("tiktok", credentials)

    # This endpoint enriches the composer panel; the real privacy/audit gate is
    # enforced at publish time. When the creator-info lookup can't run (no
    # token, expired token, TikTok API down), degrade to a 200 with empty
    # options and let the panel fall back to its defaults, rather than logging
    # a 5xx in the browser on every composer load.
    def _unavailable(reason):
        return JsonResponse(
            {
                "available": False,
                "error": reason,
                "creator_nickname": "",
                "privacy_level_options": [],
                "comment_disabled": False,
                "duet_disabled": False,
                "stitch_disabled": False,
                "max_video_post_duration_sec": None,
            }
        )

    # Refresh token if expiring
    access_token = account.oauth_access_token
    if account.token_expires_at and account.is_token_expiring_soon:
        try:
            access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception:
            return _unavailable("Token refresh failed")

    try:
        info = provider.query_creator_info(access_token)
    except Exception:
        return _unavailable("Failed to fetch creator info")

    return JsonResponse(
        {
            "available": True,
            "creator_nickname": info.get("creator_nickname", ""),
            "privacy_level_options": info.get("privacy_level_options") or [],
            "comment_disabled": bool(info.get("comment_disabled")),
            "duet_disabled": bool(info.get("duet_disabled")),
            "stitch_disabled": bool(info.get("stitch_disabled")),
            "max_video_post_duration_sec": info.get("max_video_post_duration_sec"),
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def attach_media(request, workspace_id, post_id):
    """Attach a media asset to a post."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)
    require_post_edit(request, post)
    media_asset_id = request.POST.get("media_asset_id")

    if not media_asset_id:
        return JsonResponse({"error": "media_asset_id required"}, status=400)

    from apps.media_library.models import MediaAsset

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id),
        id=media_asset_id,
    )

    max_pos = post.media_attachments.aggregate(models.Max("position"))["position__max"]
    position = (max_pos or 0) + 1

    attachment, _ = PostMedia.objects.get_or_create(
        post=post,
        media_asset=asset,
        defaults={"position": position},
    )

    # Option A: changing media on an approved post sends it back for re-approval.
    _revert_approved_to_review(post)

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": [attachment],
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


@login_required
@require_permission("create_posts")
@require_POST
def attach_pending_media(request, workspace_id):
    """Attach a library media asset as pending (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)
    media_asset_id = request.POST.get("media_asset_id")

    if not media_asset_id:
        return JsonResponse({"error": "media_asset_id required"}, status=400)

    from apps.media_library.models import MediaAsset

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id),
        id=media_asset_id,
    )

    session_key = f"pending_media_{workspace.id}"
    pending = request.session.get(session_key, [])
    asset_id_str = str(asset.id)
    if asset_id_str not in pending:
        pending.append(asset_id_str)
        request.session[session_key] = pending

    response = render(
        request,
        "composer/partials/media_list_pending.html",
        {
            "pending_assets": [asset],
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


def _attach_asset_for_composer(request, workspace, asset, post=None):
    """Attach an asset to a post, or queue it in the pending-media session.

    Post path: migrates any session-pending media first (can happen when the
    media picker still uses attach_pending_media after autosave created the
    post and updated the upload URL), then appends the asset at the next
    position. Returns the PostMedia attachment, or None on the pending path.
    """
    from apps.media_library.models import MediaAsset

    session_key = f"pending_media_{workspace.id}"

    if post is not None:
        pending_ids = request.session.get(session_key, [])
        if pending_ids:
            existing_pos = post.media_attachments.aggregate(models.Max("position"))["position__max"] or 0
            for idx, pid in enumerate(pending_ids):
                try:
                    pending_asset = MediaAsset.objects.get(id=pid, workspace=workspace)
                    PostMedia.objects.get_or_create(
                        post=post,
                        media_asset=pending_asset,
                        defaults={"position": existing_pos + idx + 1},
                    )
                except MediaAsset.DoesNotExist:
                    continue
            del request.session[session_key]

        max_pos = post.media_attachments.aggregate(models.Max("position"))["position__max"]
        position = (max_pos or 0) + 1
        return PostMedia.objects.create(post=post, media_asset=asset, position=position)

    # No post yet - store pending media IDs in session so they can be
    # attached when the post is eventually saved.
    pending = request.session.get(session_key, [])
    pending.append(str(asset.id))
    request.session[session_key] = pending
    return None


class _UploadRejectedError(Exception):
    """A composer upload failed validation; ``status`` is the HTTP code to answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _store_composer_upload(request, workspace, uploaded_file, *, images_only=False):
    """Store a composer or idea upload through the media library's own validation.

    ``create_asset`` sniffs the real type from the bytes, renames the stored
    file to the extension those bytes justify, and enforces the storage quota.
    Building the ``MediaAsset`` by hand trusted the client's Content-Type and
    kept the uploader's filename, so "probe.html" claimed as image/jpeg landed
    in the public media tree as text/html.

    Raises ``PermissionDenied`` without ``upload_media`` (the media library's
    own upload route requires it) and ``_UploadRejectedError`` for a file that fails
    validation.
    """
    from apps.media_library.quotas import StorageQuotaExceededError
    from apps.media_library.services import create_asset
    from apps.media_library.tasks import process_media_asset

    if not membership_permissions(request).get("upload_media", False):
        raise PermissionDenied("Permission denied: upload_media")

    if images_only and sniff_mime(uploaded_file) not in ALLOWED_MIME_TYPES["image"]:
        raise _UploadRejectedError("Only image files are allowed")

    try:
        asset = create_asset(
            organization=workspace.organization,
            workspace=workspace,
            uploaded_file=uploaded_file,
            uploaded_by=request.user,
            source="upload",
        )
    except ValidationError as exc:
        raise _UploadRejectedError(" ".join(exc.messages)) from exc
    except StorageQuotaExceededError as exc:
        raise _UploadRejectedError("Storage quota exceeded.", status=413) from exc

    process_media_asset(str(asset.id))
    return asset


@login_required
@require_permission("create_posts")
@require_POST
def upload_media(request, workspace_id, post_id=None):
    """Upload a file directly from the composer and optionally attach to a post."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    # Authorise the post before anything is stored, so a refused attach can't
    # leave an orphaned asset behind.
    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        require_post_edit(request, post)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)

    if post is not None:
        attachment = _attach_asset_for_composer(request, workspace, asset, post)
        # Option A: changing media on an approved post sends it back for re-approval.
        _revert_approved_to_review(post)
        response = render(
            request,
            "composer/partials/media_list.html",
            {
                "media_attachments": [attachment],
                "post": post,
                "workspace": workspace,
            },
        )
    else:
        _attach_asset_for_composer(request, workspace, asset)
        response = render(
            request,
            "composer/partials/media_list_pending.html",
            {
                "pending_assets": [asset],
                "workspace": workspace,
            },
        )

    response["X-Uploaded-Asset-Id"] = str(asset.id)
    response["X-Uploaded-Asset-Url"] = asset.file.url
    return response


@login_required
@require_permission("create_posts")
@require_POST
def remove_media(request, workspace_id, post_id, media_id):
    """Remove a media attachment from a post."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)
    require_post_edit(request, post)
    attachment = PostMedia.objects.filter(id=media_id, post=post).first()
    if attachment is not None:
        # Taking the last video off a post already scheduled to TikTok, or the
        # last image off a pin, would leave it queued to fail. Plain text,
        # because the global htmx error toast shows the body as-is and a 4xx
        # doesn't swap.
        reason = media_change_blocker(post, media_types_after=post_media_types(post, excluding=attachment))
        if reason:
            return HttpResponse(reason, status=400, content_type="text/plain")
    PostMedia.objects.filter(id=media_id, post=post).delete()

    # Option A: changing media on an approved post sends it back for re-approval.
    _revert_approved_to_review(post)

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": post.media_attachments.select_related("media_asset").all(),
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


def _asset_in_use(asset):
    """Whether any post or idea still references ``asset``."""
    return (
        PostMedia.objects.filter(media_asset=asset).exists()
        or IdeaMedia.objects.filter(media_asset=asset).exists()
        or Idea.objects.filter(media_asset=asset).exists()
    )


@login_required
@require_permission("create_posts")
@require_POST
def remove_pending_media(request, workspace_id, asset_id):
    """Remove a pending media asset (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)

    from apps.media_library.models import MediaAsset
    from apps.media_library.services import delete_asset

    session_key = f"pending_media_{workspace.id}"
    pending = request.session.get(session_key, [])
    asset_id_str = str(asset_id)
    was_pending = asset_id_str in pending
    if was_pending:
        pending.remove(asset_id_str)
        request.session[session_key] = pending

    # Delete the stored file only for this user's own fresh upload that nothing
    # uses yet. The id comes from the request, and a library asset picked as
    # pending (attach_pending_media) belongs to the library: deleting it by id
    # let any contributor destroy a teammate's asset, along with its
    # attachments on every draft, approved and published post.
    asset = None
    if was_pending:
        asset = MediaAsset.objects.filter(id=asset_id, workspace=workspace, uploaded_by=request.user).first()
    if asset and not _asset_in_use(asset):
        with contextlib.suppress(Exception):
            delete_asset(asset)

    # Return updated pending list
    pending_assets = MediaAsset.objects.filter(id__in=pending, workspace=workspace)
    response = render(
        request,
        "composer/partials/media_list_pending.html",
        {
            "pending_assets": pending_assets,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


@login_required
@require_GET
def drafts_list(request, workspace_id):
    """List all drafts for this workspace."""
    workspace = _get_workspace(request, workspace_id)
    # A post is a "draft" when at least one of its PlatformPost children is in
    # the draft state and none have moved into a more advanced workflow stage.
    # Easiest correct query: any post whose only child statuses are "draft".
    drafts = (
        Post.objects.for_workspace(workspace.id)
        .filter(platform_posts__status="draft")
        .exclude(
            platform_posts__status__in=[
                "pending_review",
                "pending_client",
                "approved",
                "scheduled",
                "publishing",
                "published",
            ]
        )
        .distinct()
        .select_related("author")
        .prefetch_related("platform_posts__social_account")
        .order_by("-updated_at")
    )

    return render(
        request,
        "composer/drafts_list.html",
        {
            "workspace": workspace,
            "drafts": drafts,
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def post_delete(request, workspace_id, post_id):
    """Delete a post or a single platform post via HTMX.

    When an ``account`` query parameter is provided, only the PlatformPost for
    that social account is removed.  If it was the last PlatformPost the parent
    Post is deleted as well.  Without the parameter the entire Post (and all
    its PlatformPosts) is deleted.

    Deleting is editing: own posts need ``create_posts``, anyone else's
    ``edit_others_posts`` — the same rule the composer applies to opening them.
    """
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)
    require_post_edit(request, post)

    account_id = request.GET.get("account") or request.POST.get("account")
    if account_id and not _is_valid_uuid(account_id):
        # A malformed id would raise ValidationError in the UUIDField lookup (a 500).
        return HttpResponse("Invalid account.", status=400)
    if account_id:
        pp = get_object_or_404(PlatformPost, post=post, social_account_id=account_id)
        pp.delete()
        # If no platform posts remain, clean up the parent post too.
        if not post.platform_posts.exists():
            post.delete()
    else:
        post.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "postChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def clone_post_view(request, workspace_id, post_id):
    """Clone a post into a fresh draft (Clone / Repost) and open the copy.

    The composer makes published/publishing posts read-only; this is the escape
    hatch to repost — the duplicate starts as a draft with the same content but
    no schedule, so it can be edited and re-queued without touching the original.
    """
    from django.urls import reverse

    from apps.composer.services import clone_post

    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)

    new_post = clone_post(post, author=request.user)
    target = reverse("composer:compose_edit", kwargs={"workspace_id": workspace.id, "post_id": new_post.id})
    if request.htmx:
        return HttpResponse(status=204, headers={"HX-Redirect": target})
    return redirect(target)


# ---------------------------------------------------------------------------
# Create landing page & Idea CRUD
# ---------------------------------------------------------------------------


def _idea_columns(workspace, tag=None):
    """Build Kanban columns from IdeaGroup for a workspace, optionally filtered by tag."""
    groups = IdeaGroup.objects.for_workspace(workspace.id).order_by("position", "created_at")

    # Ensure default groups exist for this workspace
    if not groups.exists():
        created_groups = {}
        for name, pos in [("Unassigned", 0), ("To Do", 1), ("In Progress", 2), ("Done", 3)]:
            created_groups[name] = IdeaGroup.objects.create(workspace=workspace, name=name, position=pos)
        # Seed an introductory idea in the Unassigned column
        Idea.objects.create(
            workspace=workspace,
            group=created_groups["Unassigned"],
            title="This is a place to plan \u270d\ufe0f your content",
            description="Save your Ideas before converting them into posts. Brainstorm, plan ahead, and keep everything organized in one place.",
            status=Idea.Status.UNASSIGNED,
            position=0,
        )
        groups = IdeaGroup.objects.for_workspace(workspace.id).order_by("position", "created_at")

    ideas_qs = (
        Idea.objects.for_workspace(workspace.id)
        .select_related("author", "media_asset")
        .prefetch_related("media_attachments__media_asset")
        .order_by("position", "-created_at")
    )
    if tag:
        ideas_qs = ideas_qs.filter(tags__contains=[tag])

    grouped_ideas = {str(grp.id): [] for grp in groups}
    for idea in ideas_qs:
        _prepare_idea_for_kanban(idea)

        group_key = str(idea.group_id) if idea.group_id else ""
        if group_key in grouped_ideas:
            grouped_ideas[group_key].append(idea)

    columns = []
    for grp in groups:
        columns.append(
            {
                "id": str(grp.id),
                "key": str(grp.id),
                "label": grp.name,
                "ideas": grouped_ideas.get(str(grp.id), []),
            }
        )

    # All workspace tags from the Tag model
    all_tags = list(Tag.objects.for_workspace(workspace.id).values_list("name", flat=True))

    return columns, all_tags


def _parse_media_asset_ids(raw_ids):
    """Parse ordered media ids from CSV, preserving order and removing duplicates."""
    ordered = []
    seen = set()
    for token in (raw_ids or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            normalized = str(uuid.UUID(token))
        except (ValueError, TypeError, AttributeError):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _build_idea_media_payload(idea):
    """Build ordered media payload and attachment list for Kanban rendering."""
    attachments = [att for att in idea.media_attachments.all() if att.media_asset_id and att.media_asset]
    media_payload = []
    for att in attachments:
        asset = att.media_asset
        media_payload.append(
            {
                "asset_id": str(asset.id),
                "url": asset.file.url if asset.file else "",
                "filename": asset.filename,
                "media_type": asset.media_type,
                "position": att.position,
            }
        )

    # Legacy fallback for ideas that only have the old single media pointer.
    if not media_payload and idea.media_asset_id and idea.media_asset:
        media_payload.append(
            {
                "asset_id": str(idea.media_asset_id),
                "url": idea.media_asset.file.url if idea.media_asset.file else "",
                "filename": idea.media_asset.filename,
                "media_type": idea.media_asset.media_type,
                "position": 0,
            }
        )
    return media_payload, attachments


def _prepare_idea_for_kanban(idea):
    """Attach computed media/tag fields used by Kanban templates."""
    media_payload, attachments = _build_idea_media_payload(idea)
    idea.media_payload_json = json.dumps(media_payload)
    idea.tags_payload_json = json.dumps(idea.tags or [])
    idea.media_count = len(media_payload)
    idea.cover_media = attachments[0].media_asset if attachments else idea.media_asset
    return idea


def _render_idea_card_fragment(request, idea):
    """Render a single Kanban idea card fragment."""
    _prepare_idea_for_kanban(idea)
    return render_to_string(
        "composer/partials/idea_card.html",
        {
            "idea": idea,
            "group_id": str(idea.group_id) if idea.group_id else "",
        },
        request=request,
    )


def _render_kanban_column_fragment(request, group):
    """Render a single Kanban column fragment."""
    return render_to_string(
        "composer/partials/kanban_column.html",
        {
            "col": {
                "id": str(group.id),
                "key": str(group.id),
                "label": group.name,
                "ideas": [],
            },
        },
        request=request,
    )


def _wants_json_response(request):
    """Detect whether mutation endpoint should return JSON payload."""
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


def _normalize_media_asset_ids(raw_ids="", extra_ids=None):
    """Normalize media IDs from mixed inputs while preserving first-seen order."""
    chunks = []
    if isinstance(raw_ids, str):
        chunks.append(raw_ids)
    elif raw_ids:
        chunks.extend(str(item) for item in raw_ids)
    if extra_ids:
        chunks.extend(str(item) for item in extra_ids)
    return _parse_media_asset_ids(",".join(chunks))


def _sync_idea_media_attachments(idea, workspace, ordered_asset_ids):
    """Synchronize IdeaMedia rows to match ordered ids and keep cover pointer aligned."""
    from apps.media_library.models import MediaAsset

    normalized_ids = _normalize_media_asset_ids(ordered_asset_ids)
    if normalized_ids:
        valid_assets = set(
            str(aid)
            for aid in MediaAsset.objects.filter(workspace=workspace, id__in=normalized_ids).values_list(
                "id", flat=True
            )
        )
        ordered_ids = [aid for aid in normalized_ids if aid in valid_assets]
    else:
        ordered_ids = []

    existing_attachments = list(idea.media_attachments.all())
    existing = {str(att.media_asset_id): att for att in existing_attachments}
    ids_to_keep = set(ordered_ids)
    ids_to_delete = [att.id for att in existing_attachments if str(att.media_asset_id) not in ids_to_keep]
    if ids_to_delete:
        IdeaMedia.objects.filter(id__in=ids_to_delete).delete()

    to_create = []
    to_update = []
    now = timezone.now()
    for position, asset_id in enumerate(ordered_ids):
        attachment = existing.get(asset_id)
        if attachment:
            if attachment.position != position:
                attachment.position = position
                attachment.updated_at = now
                to_update.append(attachment)
            continue
        to_create.append(
            IdeaMedia(
                idea=idea,
                media_asset_id=asset_id,
                position=position,
            )
        )

    if to_create:
        IdeaMedia.objects.bulk_create(to_create)
    if to_update:
        IdeaMedia.objects.bulk_update(to_update, ["position", "updated_at"])

    cover_id = ordered_ids[0] if ordered_ids else None
    current_cover_id = str(idea.media_asset_id) if idea.media_asset_id else None
    if current_cover_id != cover_id:
        idea.media_asset_id = cover_id
        idea.save(update_fields=["media_asset", "updated_at"])


@login_required
@require_permission("create_posts")
def create_landing(request, workspace_id):
    """Render the Create landing page with Ideas Kanban board."""
    from apps.composer.builtin_templates import (
        CATEGORIES,
        get_all_templates,
        get_featured_templates,
    )

    workspace = _get_workspace(request, workspace_id)
    tab = request.GET.get("tab", "ideas")
    tag = request.GET.get("tag")

    columns, all_tags = _idea_columns(workspace, tag)

    feeds = Feed.objects.for_workspace(workspace.id)

    context = {
        "workspace": workspace,
        "tab": tab,
        "columns": columns,
        "all_tags": all_tags,
        "active_tag": tag,
        "featured_templates": get_featured_templates(),
        "builtin_templates": get_all_templates(),
        "template_categories": CATEGORIES,
        "feeds": feeds,
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/create_landing.html", context)


@login_required
@require_permission("create_posts")
@require_POST
def idea_upload_media(request, workspace_id):
    """Upload media for Idea modals and return an asset id for reliable save binding."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file") or request.FILES.get("media")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "filename": asset.filename,
            "url": asset.file.url if asset.file else "",
            "size": asset.file_size,
            "media_type": asset.media_type,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create(request, workspace_id):
    """Create a new idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "").strip()
    description = request.POST.get("description", "").strip()
    tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    if not title:
        return HttpResponse("Title is required.", status=400)

    # Assign to the specified group or default to the first group
    group_id = request.POST.get("group")
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
    else:
        group = IdeaGroup.objects.for_workspace(workspace.id).order_by("position").first()

    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))

    # Handle media: pre-uploaded IDs (preferred), direct multipart upload fallback,
    # or legacy single pre-uploaded asset id.
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    media_asset_id = request.POST.get("media_asset_id", "").strip()
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    elif not media_asset_ids and media_asset_id:
        from apps.media_library.models import MediaAsset

        legacy_asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
        if legacy_asset:
            media_asset_ids.append(str(legacy_asset.id))

    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea = Idea.objects.create(
            workspace=workspace,
            author=request.user,
            title=title,
            description=description,
            tags=tags,
            group=group,
            status=Idea.Status.UNASSIGNED,
            media_asset_id=media_asset_ids[0] if media_asset_ids else None,
        )

        if has_multi_media_payload or media_asset_ids:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, tags)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_edit(request, workspace_id, idea_id):
    """Edit an existing idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    previous_group_id = str(idea.group_id) if idea.group_id else ""

    idea.title = request.POST.get("title", idea.title).strip()
    idea.description = request.POST.get("description", idea.description).strip()
    idea.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    group_id = request.POST.get("group", "").strip()
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
        if group:
            idea.group = group

    # Handle media attachments:
    # - preferred: ordered media_asset_ids list
    # - fallback: legacy single media_asset_id + remove_media
    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    uploaded_asset = None
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea.save(update_fields=["title", "description", "tags", "group", "updated_at"])

        if has_multi_media_payload:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)
        else:
            media_asset_id = request.POST.get("media_asset_id", "").strip()
            remove_media = request.POST.get("remove_media") == "true"

            if uploaded_asset:
                _sync_idea_media_attachments(idea, workspace, [str(uploaded_asset.id)])
            elif media_asset_id:
                from apps.media_library.models import MediaAsset

                asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
                if asset:
                    _sync_idea_media_attachments(idea, workspace, [str(asset.id)])
            elif remove_media:
                _sync_idea_media_attachments(idea, workspace, [])

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, idea.tags)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "previous_group_id": previous_group_id,
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create_post(request, workspace_id, idea_id):
    """Create a new draft post from an idea and return composer redirect metadata."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(
        Idea.objects.for_workspace(workspace.id)
        .select_related("media_asset")
        .prefetch_related("media_attachments__media_asset"),
        id=idea_id,
    )

    tags = []
    if isinstance(idea.tags, list):
        tags = [tag.strip() for tag in idea.tags if isinstance(tag, str) and tag.strip()]

    ordered_media_asset_ids = []
    seen_media_ids = set()
    for attachment in idea.media_attachments.all():
        if not attachment.media_asset_id:
            continue
        media_id = str(attachment.media_asset_id)
        if media_id in seen_media_ids:
            continue
        seen_media_ids.add(media_id)
        ordered_media_asset_ids.append(media_id)

    # Legacy fallback: old ideas may only have the single media pointer set.
    if not ordered_media_asset_ids and idea.media_asset_id:
        ordered_media_asset_ids.append(str(idea.media_asset_id))

    connected_accounts = list(
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .order_by("platform", "account_name", "id")
    )

    with transaction.atomic():
        post = Post.objects.create(
            workspace=workspace,
            author=request.user,
            title=idea.title or "",
            caption=idea.description or "",
            tags=tags,
        )

        if ordered_media_asset_ids:
            PostMedia.objects.bulk_create(
                [
                    PostMedia(
                        post=post,
                        media_asset_id=asset_id,
                        position=index,
                    )
                    for index, asset_id in enumerate(ordered_media_asset_ids)
                ]
            )

        if connected_accounts:
            PlatformPost.objects.bulk_create(
                [
                    PlatformPost(
                        post=post,
                        social_account=account,
                    )
                    for account in connected_accounts
                ]
            )

        idea.post = post
        idea.save(update_fields=["post", "updated_at"])

    from django.urls import reverse

    compose_url = reverse("composer:compose_edit", kwargs={"workspace_id": workspace.id, "post_id": post.id})
    return JsonResponse(
        {
            "ok": True,
            "post_id": str(post.id),
            "compose_url": compose_url,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_delete(request, workspace_id, idea_id):
    """Delete an idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    group_id = str(idea.group_id) if idea.group_id else ""
    idea.delete()

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea_id),
                "group_id": group_id,
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_move(request, workspace_id, idea_id):
    """Move an idea to a new column/position via HTMX (drag-and-drop)."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    new_group_id = request.POST.get("group")
    new_position = request.POST.get("position")

    # Support both group-based and legacy status-based moves
    if new_group_id:
        group = IdeaGroup.objects.filter(id=new_group_id, workspace=workspace).first()
        if group:
            idea.group = group
    else:
        new_status = request.POST.get("status")
        if new_status and new_status in dict(Idea.Status.choices):
            idea.status = new_status
    if new_position is not None:
        with contextlib.suppress(ValueError, TypeError):
            idea.position = int(new_position)
    idea.save()

    # No HX-Trigger here - the frontend handles the move optimistically
    return HttpResponse(status=204)


@login_required
@require_permission("create_posts")
@require_GET
def idea_board(request, workspace_id):
    """Return the Kanban board partial for HTMX refresh."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")
    columns, all_tags = _idea_columns(workspace, tag)

    return render(
        request,
        "composer/partials/kanban_board.html",
        {
            "workspace": workspace,
            "columns": columns,
            "all_tags": all_tags,
            "active_tag": tag,
        },
    )


# ---------------------------------------------------------------------------
# Idea Group CRUD (Kanban columns)
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_create(request, workspace_id):
    """Create a new Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        if _wants_json_response(request):
            return JsonResponse({"error": "Name is required."}, status=400)
        return HttpResponse("Name is required.", status=400)

    max_pos = IdeaGroup.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"] or 0
    group = IdeaGroup.objects.create(workspace=workspace, name=name, position=max_pos + 1)

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "group_id": str(group.id),
                "group_name": group.name,
                "column_html": _render_kanban_column_fragment(request, group),
            }
        )

    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_delete(request, workspace_id, group_id):
    """Delete an empty Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    group = get_object_or_404(IdeaGroup, id=group_id, workspace=workspace)

    if group.ideas.exists():
        if _wants_json_response(request):
            return JsonResponse({"error": "Column must be empty before deleting."}, status=400)
        return HttpResponse("Column must be empty before deleting.", status=400)

    deleted_group_id = str(group.id)
    group.delete()
    if _wants_json_response(request):
        return JsonResponse({"ok": True, "group_id": deleted_group_id})
    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_reorder(request, workspace_id):
    """Reorder Kanban columns. Expects JSON body: {"order": ["uuid1", "uuid2", ...]}."""
    workspace = _get_workspace(request, workspace_id)
    try:
        data = json.loads(request.body)
        order = data.get("order", [])
    except (json.JSONDecodeError, AttributeError):
        return HttpResponse("Invalid JSON.", status=400)

    if not order:
        return HttpResponse(status=204)

    groups = {str(g.id): g for g in IdeaGroup.objects.for_workspace(workspace.id)}
    for position, group_id in enumerate(order):
        group = groups.get(group_id)
        if group and group.position != position:
            group.position = position
            group.save(update_fields=["position"])

    return HttpResponse(status=204)


# ---------------------------------------------------------------------------
# Content Categories CRUD
# ---------------------------------------------------------------------------


@login_required
def category_list(request, workspace_id):
    """Settings page for managing content categories."""
    workspace = _get_workspace(request, workspace_id)
    categories = ContentCategory.objects.for_workspace(workspace.id)
    form = ContentCategoryForm()
    perms = membership_permissions(request)

    return render(
        request,
        "composer/categories.html",
        {
            "workspace": workspace,
            "categories": categories,
            "form": form,
            # Mirror the decorators on category_create and category_edit/delete.
            "can_create_categories": perms.get("create_posts", False),
            "can_edit_categories": perms.get("create_posts", False) and perms.get("edit_others_posts", False),
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def category_create(request, workspace_id):
    """Create a new content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    form = ContentCategoryForm(request.POST)

    if not form.is_valid():
        return HttpResponse("Invalid data.", status=400)

    category = form.save(commit=False)
    category.workspace = workspace
    max_pos = ContentCategory.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"]
    category.position = (max_pos or 0) + 1
    category.save()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


@login_required
@require_permission("create_posts")
@require_permission("edit_others_posts")
@require_POST
def category_edit(request, workspace_id, category_id):
    """Edit a content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    category = get_object_or_404(ContentCategory, id=category_id, workspace=workspace)
    form = ContentCategoryForm(request.POST, instance=category)

    if not form.is_valid():
        return HttpResponse("Invalid data.", status=400)

    form.save()
    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


@login_required
@require_permission("create_posts")
@require_permission("edit_others_posts")
@require_POST
def category_delete(request, workspace_id, category_id):
    """Delete a content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    category = get_object_or_404(ContentCategory, id=category_id, workspace=workspace)
    category.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


# ---------------------------------------------------------------------------
# Post Templates
# ---------------------------------------------------------------------------


@login_required
def template_list(request, workspace_id):
    """Settings page for managing post templates."""
    workspace = _get_workspace(request, workspace_id)
    templates = list(PostTemplate.objects.for_workspace(workspace.id).select_related("created_by"))

    return render(
        request,
        "composer/templates_list.html",
        {
            "workspace": workspace,
            "templates": templates,
            "deletable_template_ids": {tpl.id for tpl in templates if _can_delete_template(request, tpl)},
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def save_as_template(request, workspace_id, post_id):
    """Save the current post as a reusable template."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)

    name = request.POST.get("template_name", "").strip()
    if not name:
        name = f"Template from {post.caption_snippet or 'post'}"

    description = request.POST.get("template_description", "").strip()

    template_data = {
        "caption": post.caption,
        "first_comment": post.first_comment,
        "category_id": str(post.category_id) if post.category_id else None,
        "tags": post.tags,
        "platform_account_ids": [str(pp.social_account_id) for pp in post.platform_posts.all()],
        "media_asset_ids": [str(pm.media_asset_id) for pm in post.media_attachments.all()],
    }

    PostTemplate.objects.create(
        workspace=workspace,
        name=name,
        description=description,
        template_data=template_data,
        created_by=request.user,
    )

    if request.htmx:
        return HttpResponse(
            status=204,
            headers={"HX-Trigger": "templateSaved"},
        )
    return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)


def _can_delete_template(request, tpl):
    """Templates are shared: the creator may delete their own, anyone else needs ``edit_others_posts``."""
    perms = membership_permissions(request)
    if not perms.get("create_posts", False):
        return False
    return tpl.created_by_id == request.user.id or perms.get("edit_others_posts", False)


@login_required
@require_permission("create_posts")
@require_POST
def template_delete(request, workspace_id, template_id):
    """Delete a post template."""
    workspace = _get_workspace(request, workspace_id)
    tpl = get_object_or_404(PostTemplate, id=template_id, workspace=workspace)
    if not _can_delete_template(request, tpl):
        raise PermissionDenied("You do not have permission to delete this template.")
    tpl.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "templateChanged"},
    )


@login_required
@require_GET
def template_picker(request, workspace_id):
    """HTMX partial returning list of templates for the picker modal."""
    workspace = _get_workspace(request, workspace_id)
    templates = PostTemplate.objects.for_workspace(workspace.id).select_related("created_by")

    return render(
        request,
        "composer/partials/template_picker.html",
        {
            "workspace": workspace,
            "templates": templates,
        },
    )


@login_required
@require_GET
def use_template(request, workspace_id, template_id):
    """Redirect to composer with template data pre-filled."""
    workspace = _get_workspace(request, workspace_id)
    get_object_or_404(PostTemplate, id=template_id, workspace=workspace)

    from django.urls import reverse

    compose_url = reverse("composer:compose", kwargs={"workspace_id": workspace.id})
    return redirect(f"{compose_url}?template={template_id}")


# ---------------------------------------------------------------------------
# CSV Import
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
def csv_upload(request, workspace_id):
    """Render CSV upload page or handle file upload and show column mapping."""
    workspace = _get_workspace(request, workspace_id)

    if request.method == "POST" and request.FILES.get("csv_file"):
        import csv
        import io

        csv_file = request.FILES["csv_file"]
        if csv_file.size and csv_file.size > MAX_CSV_UPLOAD_BYTES:
            return render(
                request,
                "composer/csv_import.html",
                {"workspace": workspace, "error": "CSV file too large (max 5 MB)."},
            )
        decoded = csv_file.read().decode("utf-8-sig")
        reader = csv.reader(io.StringIO(decoded))
        rows = list(reader)

        if not rows:
            return render(
                request,
                "composer/csv_import.html",
                {"workspace": workspace, "error": "CSV file is empty."},
            )

        headers = rows[0]
        preview_rows = rows[1:6]  # First 5 data rows

        # Auto-detect column mapping
        field_map = {
            "date": ["date", "publish_date", "scheduled_date"],
            "time": ["time", "publish_time", "scheduled_time"],
            "platforms": ["platform", "platforms", "channel", "channels"],
            "caption": ["caption", "text", "content", "message", "body"],
            "media_url": ["media_url", "media", "image_url", "image", "video_url"],
            "category": ["category", "content_category", "type"],
            "tags": ["tags", "labels", "tag"],
            "first_comment": ["first_comment", "comment"],
        }

        auto_mapping = {}
        for col_idx, header in enumerate(headers):
            header_lower = header.strip().lower().replace(" ", "_")
            for field, aliases in field_map.items():
                if header_lower in aliases:
                    auto_mapping[field] = col_idx
                    break

        # Store CSV in session for the next step
        request.session[f"csv_import_{workspace.id}"] = {
            "headers": headers,
            "rows": rows[1:],  # Exclude header
            "filename": csv_file.name,
        }

        return render(
            request,
            "composer/partials/csv_mapping.html",
            {
                "workspace": workspace,
                "headers": headers,
                "preview_rows": preview_rows,
                "auto_mapping": auto_mapping,
                "field_choices": list(field_map.keys()),
            },
        )

    return render(
        request,
        "composer/csv_import.html",
        {"workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def csv_preview(request, workspace_id):
    """Validate CSV rows with the selected column mapping and show preview."""
    workspace = _get_workspace(request, workspace_id)
    csv_data = request.session.get(f"csv_import_{workspace.id}")

    if not csv_data:
        return HttpResponse("No CSV data found. Please upload again.", status=400)

    # Parse column mapping from POST
    mapping = {}
    for field in ["date", "time", "platforms", "caption", "media_url", "category", "tags", "first_comment"]:
        col_idx = request.POST.get(f"map_{field}", "")
        if col_idx != "":
            import contextlib

            with contextlib.suppress(ValueError, TypeError):
                mapping[field] = int(col_idx)

    rows = csv_data["rows"]
    errors = []
    valid_count = 0

    from apps.social_accounts.models import PlatformCredential, SocialAccount

    valid_platforms = {p[0].lower() for p in PlatformCredential.Platform.choices}
    import zoneinfo

    preview_tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
    connected_accounts = set(
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .values_list("platform", flat=True)
    )

    for row_idx, row in enumerate(rows, start=2):  # Row 2 = first data row
        row_errors = []

        # Validate date
        if "date" in mapping:
            date_val = row[mapping["date"]].strip() if mapping["date"] < len(row) else ""
            if date_val:
                try:
                    from datetime import date as date_cls

                    date_cls.fromisoformat(date_val)
                except ValueError:
                    row_errors.append(f"Invalid date format '{date_val}' (expected YYYY-MM-DD)")
                else:
                    # A past date would be published straight away once
                    # scheduled, so report it here instead (#307).
                    from datetime import time as time_cls

                    time_val = ""
                    if "time" in mapping and mapping["time"] < len(row):
                        time_val = row[mapping["time"]].strip()
                    try:
                        row_time = datetime.strptime(time_val, "%H:%M").time() if time_val else time_cls(9, 0)
                    except ValueError:
                        row_time = time_cls(9, 0)
                    row_dt = datetime.combine(date_cls.fromisoformat(date_val), row_time).replace(tzinfo=preview_tz)
                    if row_dt <= timezone.now():
                        row_errors.append(f"Date '{date_val}' is in the past")
            else:
                row_errors.append("Date is empty")

        # Validate platforms
        if "platforms" in mapping:
            platforms_val = row[mapping["platforms"]].strip() if mapping["platforms"] < len(row) else ""
            if platforms_val:
                for p in platforms_val.split(","):
                    p = p.strip().lower()
                    if p and p not in valid_platforms:
                        row_errors.append(f"Unknown platform '{p}'")
                    elif p and p not in connected_accounts:
                        row_errors.append(f"Platform '{p}' is not connected")

        # Validate caption
        if "caption" in mapping:
            caption_val = row[mapping["caption"]].strip() if mapping["caption"] < len(row) else ""
            if not caption_val:
                row_errors.append("Caption is empty")

        if row_errors:
            errors.append({"row": row_idx, "errors": row_errors})
        else:
            valid_count += 1

    # Store mapping in session
    request.session[f"csv_mapping_{workspace.id}"] = mapping

    return render(
        request,
        "composer/partials/csv_validation.html",
        {
            "workspace": workspace,
            "total_rows": len(rows),
            "valid_count": valid_count,
            "errors": errors[:50],  # Show max 50 errors
            "has_more_errors": len(errors) > 50,
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def csv_confirm_import(request, workspace_id):
    """Kick off the CSV import as a background job."""
    workspace = _get_workspace(request, workspace_id)
    csv_data = request.session.get(f"csv_import_{workspace.id}")
    mapping = request.session.get(f"csv_mapping_{workspace.id}")

    if not csv_data or not mapping:
        return HttpResponse("No CSV data found. Please upload again.", status=400)

    from apps.social_accounts.models import SocialAccount

    rows = csv_data["rows"]
    created_count = 0
    error_count = 0
    # Dated rows for platforms a CSV row can never satisfy: it carries no
    # media and no Pinterest board. Those are kept as drafts at their date
    # rather than scheduled to fail, and the result screen says so.
    drafted_count = 0
    drafted_platforms: set[str] = set()
    # Where the workspace requires approval nothing goes out unreviewed, so
    # dated rows land as drafts on their date, for the team to submit.
    try:
        _require_approval_gate_passes(workspace)
    except ValueError:
        review_required = True
    else:
        review_required = False

    for row in rows:
        try:
            caption = row[mapping["caption"]].strip() if "caption" in mapping and mapping["caption"] < len(row) else ""
            if not caption:
                error_count += 1
                continue

            post = Post(
                workspace=workspace,
                author=request.user,
                caption=caption,
            )
            initial_pp_status = "draft"

            # Date + time
            if "date" in mapping and mapping["date"] < len(row):
                date_str = row[mapping["date"]].strip()
                time_str = ""
                if "time" in mapping and mapping["time"] < len(row):
                    time_str = row[mapping["time"]].strip()

                if date_str:
                    import zoneinfo

                    ws_tz = workspace.effective_timezone or "UTC"
                    tz = zoneinfo.ZoneInfo(ws_tz)
                    from datetime import time as time_cls

                    d = datetime.strptime(date_str, "%Y-%m-%d").date()
                    t = datetime.strptime(time_str, "%H:%M").time() if time_str else time_cls(9, 0)
                    naive_dt = datetime.combine(d, t)
                    post.scheduled_at = naive_dt.replace(tzinfo=tz)
                    initial_pp_status = "draft" if review_required else "scheduled"
                    # Never schedule a row whose time has already passed: the
                    # publisher would send it immediately (#307).
                    if post.scheduled_at <= timezone.now():
                        initial_pp_status = "draft"

            # First comment
            if "first_comment" in mapping and mapping["first_comment"] < len(row):
                post.first_comment = row[mapping["first_comment"]].strip()

            # Tags
            if "tags" in mapping and mapping["tags"] < len(row):
                tags_raw = row[mapping["tags"]].strip()
                if tags_raw:
                    post.tags = [t.strip() for t in tags_raw.split(",") if t.strip()]

            # Category
            if "category" in mapping and mapping["category"] < len(row):
                cat_name = row[mapping["category"]].strip()
                if cat_name:
                    cat, _ = ContentCategory.objects.get_or_create(
                        workspace=workspace,
                        name=cat_name,
                        defaults={"color": "#3B82F6"},
                    )
                    post.category = cat

            post.save()

            # Platforms
            if "platforms" in mapping and mapping["platforms"] < len(row):
                platforms_str = row[mapping["platforms"]].strip()
                if platforms_str:
                    for p in platforms_str.split(","):
                        p = p.strip().lower()
                        accounts = SocialAccount.objects.filter(
                            workspace=workspace,
                            platform=p,
                            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
                        )
                        for acc in accounts:
                            status = initial_pp_status
                            if status == "scheduled" and publish_blocker(acc, media_types=set()):
                                status = "draft"
                            _pp, created = PlatformPost.objects.get_or_create(
                                post=post,
                                social_account=acc,
                                defaults={
                                    "status": status,
                                    "scheduled_at": post.scheduled_at,
                                },
                            )
                            if created and status != initial_pp_status:
                                drafted_count += 1
                                drafted_platforms.add(acc.get_platform_display())

            created_count += 1
        except Exception:
            error_count += 1

    # Clean up session data
    request.session.pop(f"csv_import_{workspace.id}", None)
    request.session.pop(f"csv_mapping_{workspace.id}", None)

    return render(
        request,
        "composer/partials/csv_progress.html",
        {
            "workspace": workspace,
            "created_count": created_count,
            "error_count": error_count,
            "total_rows": len(rows),
            "drafted_count": drafted_count,
            "drafted_platforms": get_text_list(sorted(drafted_platforms), "and"),
            "review_required": review_required,
        },
    )


# ---------------------------------------------------------------------------
# Tag CRUD (JSON API endpoints)
# ---------------------------------------------------------------------------


def _sync_tags_to_model(workspace, tag_names):
    """Ensure Tag records exist for all given tag names in a workspace."""
    if not tag_names:
        return
    existing = set(Tag.objects.for_workspace(workspace.id).filter(name__in=tag_names).values_list("name", flat=True))
    new_tags = [Tag(workspace=workspace, name=name) for name in tag_names if name not in existing]
    if new_tags:
        Tag.objects.bulk_create(new_tags, ignore_conflicts=True)


@login_required
@require_GET
def tag_list(request, workspace_id):
    """Return workspace tags as JSON, optionally filtered by search query."""
    workspace = _get_workspace(request, workspace_id)
    q = request.GET.get("q", "").strip().lower()
    tags = Tag.objects.for_workspace(workspace.id)
    if q:
        tags = tags.filter(name__icontains=q)
    tag_data = [{"id": str(t.id), "name": t.name} for t in tags[:50]]
    return JsonResponse(tag_data, safe=False)


@login_required
@require_permission("create_posts")
@require_POST
def tag_create(request, workspace_id):
    """Create a new tag and return it as JSON."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "Tag name is required."}, status=400)
    tag, created = Tag.objects.get_or_create(workspace=workspace, name=name)
    return JsonResponse({"id": str(tag.id), "name": tag.name, "created": created})


# ── Feeds ──────────────────────────────────────────────────────────────────


FEED_EVENTS_PAGE_SIZE = 15
FEED_EVENTS_CACHE_TTL_SECONDS = 10 * 60
_IMG_SRC_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)


def _feed_events_cache_key(workspace_id):
    return f"composer:feed-events:{workspace_id}"


def _normalize_selected_feed_id(selected_feed_id, feeds):
    valid_feed_ids = {str(feed.id) for feed in feeds}
    if selected_feed_id in valid_feed_ids:
        return selected_feed_id
    return "all"


def _coerce_positive_int(value, default=0):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _xml_local_name(tag):
    """Return local XML tag name without namespace."""
    if not tag:
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    if ":" in tag:
        return tag.split(":", 1)[-1].lower()
    return tag.lower()


def _first_child(element, *names):
    wanted = {name.lower() for name in names}
    for child in element:
        if _xml_local_name(child.tag) in wanted:
            return child
    return None


def _first_child_text(element, *names):
    child = _first_child(element, *names)
    if child is None:
        return ""
    return (child.text or "").strip()


def _extract_atom_link(entry):
    for child in entry:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "").strip().lower()
        if href and rel in ("", "alternate"):
            return href
    for child in entry:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if href:
            return href
    return ""


def _extract_image_url(entry, summary_raw):
    for node in entry.iter():
        name = _xml_local_name(node.tag)
        if name not in {"thumbnail", "content", "enclosure"}:
            continue
        url = (node.attrib.get("url") or node.attrib.get("href") or node.attrib.get("src") or "").strip()
        media_type = (node.attrib.get("type") or "").lower()
        medium = (node.attrib.get("medium") or "").lower()
        if url and (name == "thumbnail" or medium == "image" or media_type.startswith("image/") or not media_type):
            return url

    if summary_raw:
        match = _IMG_SRC_RE.search(summary_raw)
        if match:
            return match.group(1)
    return ""


def _clean_summary(raw_summary):
    if not raw_summary:
        return ""
    return re.sub(r"\s+", " ", strip_tags(raw_summary)).strip()


def _parse_published_at(raw_value):
    if not raw_value:
        return None
    with contextlib.suppress(ValueError, TypeError, OverflowError):
        parsed = date_parser.parse(raw_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _parse_feed_document(xml_content):
    """Parse RSS/Atom document into metadata and raw entries.

    Uses safe_xml_fromstring to bound size and reject DTD/entity-bearing
    payloads (billion-laughs defence).
    """
    if isinstance(xml_content, str):
        xml_content = xml_content.encode("utf-8", errors="replace")
    root = safe_xml_fromstring(xml_content)
    if root is None:
        return None

    root_name = _xml_local_name(root.tag)
    if root_name == "rss":
        channel = _first_child(root, "channel")
        if channel is None:
            return None
        entries = [child for child in channel if _xml_local_name(child.tag) == "item"]
        return {
            "title": _first_child_text(channel, "title"),
            "website_url": _first_child_text(channel, "link"),
            "entries": entries,
            "entry_kind": "rss",
        }

    if root_name == "feed":
        entries = [child for child in root if _xml_local_name(child.tag) == "entry"]
        return {
            "title": _first_child_text(root, "title"),
            "website_url": _extract_atom_link(root),
            "entries": entries,
            "entry_kind": "atom",
        }

    if root_name == "rdf":
        channel = _first_child(root, "channel")
        entries = [child for child in root if _xml_local_name(child.tag) == "item"]
        return {
            "title": _first_child_text(channel, "title") if channel is not None else "",
            "website_url": _first_child_text(channel, "link") if channel is not None else "",
            "entries": entries,
            "entry_kind": "rss",
        }

    return None


def _build_event_from_entry(feed, parsed_feed, entry):
    kind = parsed_feed["entry_kind"]
    if kind == "atom":
        raw_title = _first_child_text(entry, "title")
        raw_link = _extract_atom_link(entry)
        raw_summary = _first_child_text(entry, "summary") or _first_child_text(entry, "content")
        raw_published = (
            _first_child_text(entry, "published")
            or _first_child_text(entry, "updated")
            or _first_child_text(entry, "issued")
        )
    else:
        raw_title = _first_child_text(entry, "title")
        raw_link = _first_child_text(entry, "link")
        raw_summary = (
            _first_child_text(entry, "description")
            or _first_child_text(entry, "summary")
            or _first_child_text(entry, "content")
        )
        raw_published = (
            _first_child_text(entry, "pubDate")
            or _first_child_text(entry, "published")
            or _first_child_text(entry, "updated")
            or _first_child_text(entry, "date")
        )

    title = raw_title or parsed_feed["title"] or feed.name or "Untitled"
    link = raw_link or parsed_feed["website_url"] or feed.website_url
    summary = _clean_summary(raw_summary)
    image_url = _extract_image_url(entry, raw_summary)
    published_at = _parse_published_at(raw_published)
    event_id = (link or f"{feed.id}:{title}:{raw_published}").strip()
    return {
        "event_id": event_id,
        "feed_id": str(feed.id),
        "feed_name": feed.name,
        "feed_favicon_url": feed.favicon_url,
        "feed_website_url": feed.website_url or parsed_feed["website_url"],
        "title": title,
        "link": link,
        "summary": summary,
        "image_url": image_url,
        "published_at": published_at,
    }


def _safe_fetch_feed(url, headers, *, timeout=8.0, max_redirects=5):
    """Fetch *url* with manual redirect handling, re-validating each hop with
    is_safe_url. Returns (response, final_url) on success or (None, None) on
    any reject path (initial-URL failed SSRF check, intermediate hop failed
    SSRF check, broken redirect, transport error).
    """
    if not is_safe_url(url):
        return None, None
    current_url = url
    try:
        response = httpx.get(current_url, headers=headers, timeout=timeout, follow_redirects=False)
    except httpx.RequestError:
        return None, None
    for _ in range(max_redirects):
        if response.status_code not in (301, 302, 303, 307, 308):
            return response, current_url
        location = response.headers.get("Location")
        if not location:
            return None, None
        next_url = urljoin(current_url, location)
        if not is_safe_url(next_url):
            return None, None
        try:
            response = httpx.get(next_url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.RequestError:
            return None, None
        current_url = next_url
    # Too many redirects.
    return None, None


def _fetch_feed_events_for_workspace(feeds):
    """Fetch and aggregate recent events across all workspace feeds.

    Each feed is re-validated against is_safe_url at fetch time (not just at
    add time), and redirects are followed manually with per-hop SSRF checks.
    This closes the DNS-rebind / redirect-bait window that would otherwise
    let a previously-valid feed URL reach internal hosts on subsequent polls.
    """
    if not feeds:
        return []

    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        "User-Agent": "Brightbean RSS Reader/1.0",
    }
    all_events = []
    for feed in feeds:
        response, _final_url = _safe_fetch_feed(feed.url, headers)
        if response is None or response.status_code >= 400:
            continue
        parsed_feed = _parse_feed_document(response.content)
        if not parsed_feed:
            continue
        for entry in parsed_feed["entries"][:50]:
            all_events.append(_build_event_from_entry(feed, parsed_feed, entry))

    deduped_events = []
    seen = set()
    for event in all_events:
        dedupe_key = (event["feed_id"], event["event_id"])
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deduped_events.append(event)

    deduped_events.sort(
        key=lambda event: event["published_at"] or datetime(1970, 1, 1, tzinfo=UTC),
        reverse=True,
    )
    return deduped_events


def _get_cached_workspace_feed_events(workspace, feeds, force_refresh=False):
    """Return cached feed events and last refresh time for workspace feeds."""
    cache_key = _feed_events_cache_key(workspace.id)
    signature = tuple((str(feed.id), feed.url, feed.name, feed.website_url) for feed in feeds)
    cached = cache.get(cache_key)
    if cached and not force_refresh and cached.get("signature") == signature:
        return cached.get("events", []), cached.get("fetched_at")

    events = _fetch_feed_events_for_workspace(feeds)
    fetched_at = timezone.now()
    cache.set(
        cache_key,
        {
            "signature": signature,
            "events": events,
            "fetched_at": fetched_at,
        },
        FEED_EVENTS_CACHE_TTL_SECONDS,
    )
    return events, fetched_at


def _filter_events_for_feed(events, selected_feed_id):
    if selected_feed_id == "all":
        return events
    return [event for event in events if event["feed_id"] == selected_feed_id]


def _build_feed_events_context(workspace, selected_feed_id="all", offset=0):
    feeds = list(Feed.objects.for_workspace(workspace.id))
    selected_feed_id = _normalize_selected_feed_id(selected_feed_id, feeds)
    selected_feed = next((feed for feed in feeds if str(feed.id) == selected_feed_id), None)
    events, last_refreshed_at = _get_cached_workspace_feed_events(workspace, feeds)
    filtered_events = _filter_events_for_feed(events, selected_feed_id)
    page_events = filtered_events[offset : offset + FEED_EVENTS_PAGE_SIZE]
    next_offset = offset + FEED_EVENTS_PAGE_SIZE
    has_more = len(filtered_events) > next_offset
    return {
        "feeds": feeds,
        "selected_feed_id": selected_feed_id,
        "selected_feed": selected_feed,
        "events": page_events,
        "next_offset": next_offset,
        "has_more": has_more,
        "last_refreshed_at": last_refreshed_at,
        "total_event_count": len(filtered_events),
    }


def _render_feeds_tab(
    request,
    workspace,
    *,
    show_add_modal=False,
    add_rss_url="",
    add_error="",
    selected_feed_id="all",
):
    """Render the feeds tab partial with modal state and first event page."""
    context = _build_feed_events_context(workspace, selected_feed_id=selected_feed_id, offset=0)
    context.update(
        {
            "workspace": workspace,
            "show_add_modal": show_add_modal,
            "add_rss_url": add_rss_url,
            "add_error": add_error,
        }
    )
    return render(request, "composer/partials/feeds_tab.html", context)


def _validate_rss_url(rss_url):
    """Validate that a URL points to a reachable RSS/Atom XML feed."""
    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        "User-Agent": "Brightbean RSS Validator/1.0",
    }
    response, _final_url = _safe_fetch_feed(rss_url, headers)
    if response is None:
        return False, "Could not reach this URL. Please check the link and try again.", {}

    if response.status_code >= 400:
        return False, "This URL could not be loaded as a feed.", {}

    parsed_feed = _parse_feed_document(response.content)
    if not parsed_feed:
        return False, "This URL is reachable, but it does not appear to be a valid RSS/Atom feed.", {}

    return (
        True,
        "",
        {
            "title": parsed_feed.get("title", "").strip(),
            "website_url": parsed_feed.get("website_url", "").strip(),
        },
    )


@login_required
@require_permission("create_posts")
@require_GET
def feed_list(request, workspace_id):
    """Return the feeds tab partial (empty state or feed list)."""
    workspace = _get_workspace(request, workspace_id)
    selected_feed_id = request.GET.get("feed_id", "all")
    is_append = request.GET.get("append") == "1"
    offset = _coerce_positive_int(request.GET.get("offset"), default=0)

    if is_append:
        context = _build_feed_events_context(workspace, selected_feed_id=selected_feed_id, offset=offset)
        context.update(
            {
                "workspace": workspace,
                "show_empty": False,
            }
        )
        return render(request, "composer/partials/feed_events_batch.html", context)

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_POST
def feed_add(request, workspace_id):
    """Add a feed subscription to the workspace."""
    from django.core.exceptions import ValidationError
    from django.core.validators import URLValidator

    workspace = _get_workspace(request, workspace_id)
    rss_url = request.POST.get("rss_url", "").strip()
    name = request.POST.get("name", "").strip()
    website_url = request.POST.get("website_url", "").strip()
    source = request.POST.get("source", "")
    category = request.POST.get("category", "brightbean-favorites")
    selected_feed_id = request.POST.get("feed_id", "all")
    derived_metadata = {}

    if not rss_url:
        if source == "explore":
            return HttpResponse("Feed URL is required.", status=400)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Feed URL is required.",
            selected_feed_id=selected_feed_id,
        )

    validator = URLValidator()
    try:
        validator(rss_url)
    except ValidationError:
        if source == "explore":
            return HttpResponse("Invalid URL.", status=400)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Invalid URL.",
            selected_feed_id=selected_feed_id,
        )

    if source != "explore":
        is_valid_rss, validation_error, derived_metadata = _validate_rss_url(rss_url)
        if not is_valid_rss:
            return _render_feeds_tab(
                request,
                workspace,
                show_add_modal=True,
                add_rss_url=rss_url,
                add_error=validation_error,
                selected_feed_id=selected_feed_id,
            )

    if Feed.objects.for_workspace(workspace.id).filter(url=rss_url).exists():
        # Already subscribed - if from explore, just re-render explore view
        if source == "explore":
            return _render_explore(request, workspace, category)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Already subscribed to this feed.",
            selected_feed_id=selected_feed_id,
        )

    resolved_name = name or derived_metadata.get("title") or rss_url
    resolved_website_url = website_url or derived_metadata.get("website_url", "")
    Feed.objects.create(
        workspace=workspace,
        name=resolved_name,
        url=rss_url,
        website_url=resolved_website_url,
        added_by=request.user,
    )
    cache.delete(_feed_events_cache_key(workspace.id))

    if source == "explore":
        response = _render_explore(request, workspace, category)
        response["HX-Trigger"] = "feedsUpdated"
        return response

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_POST
def feed_delete(request, workspace_id, feed_id):
    """Remove a feed subscription."""
    workspace = _get_workspace(request, workspace_id)
    selected_feed_id = request.POST.get("feed_id", "all")
    feed = get_object_or_404(Feed, id=feed_id, workspace=workspace)
    feed.delete()
    cache.delete(_feed_events_cache_key(workspace.id))

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_GET
def feed_explore(request, workspace_id):
    """Return the explore feeds modal content for a given category."""
    workspace = _get_workspace(request, workspace_id)
    category = request.GET.get("category", "brightbean-favorites")
    return _render_explore(request, workspace, category)


def _render_explore(request, workspace, category):
    """Shared helper to render the explore feeds partial."""
    from .curated_feeds import get_feed_categories, get_feeds_for_category

    subscribed_urls = set(Feed.objects.for_workspace(workspace.id).values_list("url", flat=True))
    curated = get_feeds_for_category(category)
    for feed in curated:
        feed["subscribed"] = feed["rss"] in subscribed_urls

    return render(
        request,
        "composer/partials/feeds_explore.html",
        {
            "workspace": workspace,
            "categories": get_feed_categories(),
            "active_category": category,
            "curated_feeds": curated,
        },
    )
