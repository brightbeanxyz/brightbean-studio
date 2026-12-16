from django.urls import path

from . import reddit_views, views

app_name = "social_accounts"

urlpatterns = [
    # Workspace-scoped views
    path(
        "<uuid:workspace_id>/",
        views.account_list,
        name="list",
    ),
    path(
        "<uuid:workspace_id>/connect/",
        views.connect_platform,
        name="connect",
    ),
    path(
        "<uuid:workspace_id>/connect/bluesky/",
        views.connect_bluesky,
        name="connect_bluesky",
    ),
    path(
        "<uuid:workspace_id>/connect/mastodon/",
        views.connect_mastodon,
        name="connect_mastodon",
    ),
    path(
        "<uuid:workspace_id>/connect/devto/",
        views.connect_devto,
        name="connect_devto",
    ),
    path(
        "<uuid:workspace_id>/connect/reddit/",
        reddit_views.connect_reddit,
        name="connect_reddit",
    ),
    path(
        "<uuid:workspace_id>/connect/reddit/subreddits/",
        reddit_views.select_subreddit,
        name="select_subreddit",
    ),
    # Reddit is connected through Composio, which returns here rather than to
    # the OAuth callback below. Listed first: the generic pattern would match.
    path(
        "callback/reddit/",
        reddit_views.reddit_callback,
        name="reddit_callback",
    ),
    # OAuth callback (not workspace-scoped - platform redirects here)
    path(
        "callback/<str:platform>/",
        views.oauth_callback,
        name="oauth_callback",
    ),
    # Account selection (Facebook multi-page)
    path(
        "select-account/",
        views.select_account,
        name="select_account",
    ),
    # Per-account actions
    path(
        "<uuid:workspace_id>/<uuid:account_id>/reconnect/",
        views.reconnect,
        name="reconnect",
    ),
    path(
        "<uuid:workspace_id>/<uuid:account_id>/retry-webhooks/",
        views.retry_webhooks,
        name="retry_webhooks",
    ),
    path(
        "<uuid:workspace_id>/<uuid:account_id>/disconnect/",
        views.disconnect,
        name="disconnect",
    ),
]
