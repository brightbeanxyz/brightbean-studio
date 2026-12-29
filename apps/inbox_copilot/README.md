# Inbox Copilot

An optional review step in the Inbox. Every member with Inbox and reply permissions can connect a personal OpenAI project key per workspace. No default key, external scheduler or additional dependency is required.

## Install on upstream Brightbean

Check out the feature branch before building the app and worker. Run the normal database migrations. The post-migration hook registers a recurring task for the existing general worker. The worker processes at most one draft per run, scheduled every 15 seconds. Large workloads may queue.

    python manage.py check
    python manage.py makemigrations --check --dry-run inbox_copilot
    pytest apps/inbox_copilot
    python manage.py migrate

Use a staging database and rebuild both services together. Ensure SECRET_KEY and ENCRYPTION_KEY_SALT are stable, use HTTPS and disable production debug logging. Check local customizations for competing Copilot routes or jobs before applying. Do not run two drafting workers for the same account.

## Use

1. Open Inbox → Copilot. Enter a dedicated OpenAI API key, select accounts and optionally add voice notes. Saving a key does not test or charge it.
2. Leave automatic drafting off for manual use. Open an unanswered public comment and choose Draft reply. Review, regenerate, dismiss, or choose Use & edit. Sending requires the normal Inbox action. Existing Inbox drafts, answered comments, DMs, negative comments, mentions and archived items are skipped.
3. To draft automatically, opt in and save. Only comments received since that save within the past day are considered. Separate members opting into the same account can incur separate costs.
4. A blank key keeps the saved key. Saving clears private suggestions and resets the automatic start time. Removing a key deletes its profile and suggestions. Revoke the credential at OpenAI to invalidate it. Requests already in flight may finish.

## Data and limits

Requests to OpenAI use gpt-4.1-mini with store disabled. They can include the public comment, public parent, published post caption, notes and up to ten sent public replies by this member on this account. Basic redaction is best effort. Follow platform rules and obtain permission before sending data. Review output for unsupported claims.

The key and draft body use the host's encrypted fields. Protect database backups, application secrets and logs. A trusted server operator is required. The key is excluded from Django serialization. Logical exports require key reentry. Full database backups can retain deleted credentials. The credential never appears in worker task arguments. Suggestions expire after 14 days with the worker running.

The daily cap counts attempts per profile, resets at midnight UTC and defaults to ten. Removing and recreating a profile resets its count. Configure provider-side limits as well. On credentials or quota errors, update settings after correcting access. Temporary errors pause drafting for ten minutes. The worker never sends replies.

## Staging checks

Test two members and two workspaces. Verify separate keys, no cross-account suggestions, manual drafting, opt-in automatic drafts, a revoked permission, key removal during generation and restart persistence. Confirm no outbound social replies. Before reverting, disable the registered process_copilot job and remove its schedule, then reverse the app migration only if intentionally discarding profiles and suggestions.
