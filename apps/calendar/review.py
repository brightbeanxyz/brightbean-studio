"""Post review: every post in a workspace, one at a time, with a place to leave notes.

One item is what a reader would call "one post": the channel copies of the same
media on the same day are shown together, whether they are children of one
``Post`` or separate posts.
"""

import zoneinfo
from dataclasses import dataclass, field

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.approvals import comments as comment_service
from apps.approvals.models import PostComment
from apps.composer.models import PlatformPost, PostMedia
from apps.members.models import WorkspaceMembership

from .views import _get_workspace


@dataclass
class Item:
    at: object
    post_ids: list = field(default_factory=list)
    platform_post_ids: list = field(default_factory=list)
    statuses: set = field(default_factory=set)

    @property
    def key(self):
        return str(self.post_ids[0])


def build_items(workspace, tz):
    """Every post of the workspace as ``Item`` rows, oldest first.

    Only ids and dates are read here, so the page stays quick on large
    workspaces; the one item being shown is loaded in full by the view.
    """
    media = {}
    for post_id, asset_id in (
        PostMedia.objects.filter(post__workspace=workspace)
        .order_by("position")
        .values_list("post_id", "media_asset_id")
    ):
        media.setdefault(post_id, []).append(asset_id)

    rows = PlatformPost.objects.filter(post__workspace=workspace).values_list(
        "id",
        "post_id",
        "status",
        "published_at",
        "scheduled_at",
        "post__scheduled_at",
        "post__published_at",
        "post__created_at",
    )
    dated = sorted(
        ((published or scheduled or post_scheduled or post_published or created), str(pp_id), pp_id, post_id, status)
        for pp_id, post_id, status, published, scheduled, post_scheduled, post_published, created in rows
    )

    items = {}
    for at, _, pp_id, post_id, status in dated:
        group = (tuple(media.get(post_id, ())) or post_id, at.astimezone(tz).date())
        item = items.setdefault(group, Item(at=at))
        if post_id not in item.post_ids:
            item.post_ids.append(post_id)
        item.platform_post_ids.append(pp_id)
        item.statuses.add(status)
    return sorted(items.values(), key=lambda item: item.at)


def _pick(items, wanted):
    """Index of the item holding post ``wanted``; else the next one due."""
    for index, item in enumerate(items):
        if wanted in {str(post_id) for post_id in item.post_ids}:
            return index
    now = timezone.now()
    return next((index for index, item in enumerate(items) if item.at >= now), len(items) - 1)


@login_required
@require_http_methods(["GET", "POST"])
def review(request, workspace_id):
    workspace = _get_workspace(request, workspace_id)
    membership = WorkspaceMembership.objects.get(user=request.user, workspace=workspace)
    if membership.workspace_role == WorkspaceMembership.WorkspaceRole.CLIENT:
        # Clients review through the portal; notes here are for the team.
        raise PermissionDenied("Post review is for team members.")

    tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
    items = build_items(workspace, tz)
    context = {"workspace": workspace, "total": len(items), "timezone_name": str(tz)}
    if not items:
        return render(request, "calendar/review.html", context)

    index = _pick(items, request.POST.get("post") or request.GET.get("post"))
    item = items[index]
    platform_posts = list(
        PlatformPost.objects.filter(id__in=item.platform_post_ids)
        .select_related("post", "post__workspace", "social_account")
        .order_by("social_account__platform", "id")
    )
    posts = {pp.post_id: pp.post for pp in platform_posts}
    here = reverse("calendar:review", kwargs={"workspace_id": workspace.id}) + f"?post={item.key}"

    if request.method == "POST":
        body = request.POST.get("body", "").strip()
        if body:
            comment_service.create_comment(
                post=posts[item.post_ids[0]],
                author=request.user,
                body=body,
                visibility=PostComment.Visibility.INTERNAL,
            )
        return redirect(here + ("&saved=1" if body else ""))

    media = []
    captions = {}
    for pp in platform_posts:
        for asset in pp.effective_media_assets():
            if asset.file and all(asset.id != seen.id for seen in media):
                media.append(asset)
        caption = pp.effective_caption or ""
        channels = captions.setdefault(caption, [])
        if pp.social_account.get_platform_display() not in channels:
            channels.append(pp.social_account.get_platform_display())

    notes = (
        PostComment.objects.filter(post_id__in=item.post_ids, deleted_at__isnull=True)
        .select_related("author")
        .order_by("created_at")
    )

    def link(position):
        return f"?post={items[position].key}" if 0 <= position < len(items) else ""

    def label(entry):
        published = "✓ " if PlatformPost.Status.PUBLISHED in entry.statuses else ""
        return f"{published}{entry.at.astimezone(tz):%d/%m/%Y %H:%M}"

    context.update(
        {
            "item": item,
            "number": index + 1,
            "when": item.at.astimezone(tz),
            "platform_posts": platform_posts,
            "media": media,
            "captions": captions.items(),
            "notes": notes,
            "saved": request.GET.get("saved") == "1",
            "previous_link": link(index - 1),
            "next_link": link(index + 1),
            "choices": [(entry.key, f"{n}. {label(entry)}") for n, entry in enumerate(items, start=1)],
        }
    )
    return render(request, "calendar/review.html", context)
