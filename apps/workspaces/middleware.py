"""Records when a person last used a workspace in the web app."""

from datetime import timedelta

from django.utils import timezone

# How stale ``Workspace.last_used_at`` may get before a request rewrites it.
# The reader (the inbox's poll cadence) counts in days, so one write per
# workspace per quarter hour is plenty, and most requests write nothing.
TOUCH_INTERVAL = timedelta(minutes=15)


class WorkspaceActivityMiddleware:
    """Stamp ``request.workspace.last_used_at`` after a member's request.

    Runs inside ``RBACMiddleware``, which resolves the workspace and its
    membership; a request without both (anonymous, static, a page outside any
    workspace) stamps nothing. Compares against the value already loaded, so
    a fresh stamp costs no query at all.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        workspace = getattr(request, "workspace", None)
        if workspace is not None and getattr(request, "workspace_membership", None) is not None:
            now = timezone.now()
            last = workspace.last_used_at
            if last is None or last <= now - TOUCH_INTERVAL:
                from .models import Workspace

                Workspace.objects.filter(pk=workspace.pk).update(last_used_at=now)
                workspace.last_used_at = now
        return response
