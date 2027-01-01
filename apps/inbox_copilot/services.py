import hashlib

from apps.inbox.models import InboxReply

from .provider import clean


def fingerprint(message):
    return hashlib.sha256(message.body.encode()).hexdigest()


def can_reply(member):
    perms = member.effective_permissions
    return member.user.is_active and perms.get("use_inbox") and perms.get("reply_from_inbox")


def eligible(profile, message):
    member = profile.member
    account = message.social_account
    if not (
        can_reply(member)
        and message.workspace_id == member.workspace_id == account.workspace_id
        and message.message_type == "comment"
        and message.status in ("open", "unread")
        and message.sentiment != "negative"
        and message.body.strip()
        and profile.accounts.filter(pk=account.pk).exists()
        and not message.replies.exists()
    ):
        return False
    extra = message.extra or {}
    if extra.get("is_echo") or extra.get("is_deleted"):
        return False
    if account.account_platform_id and str(extra.get("sender_id")) == str(account.account_platform_id):
        return False

    def norm(value):
        return (value or "").strip().lstrip("@").casefold()

    own = {norm(account.account_name), norm(account.account_handle)} - {""}
    return not own.intersection([norm(message.sender_name), norm(message.sender_handle)])


def context(profile, message):
    replies = (
        InboxReply.objects.filter(
            author_id=profile.member.user_id,
            status="sent",
            sent_at__isnull=False,
            inbox_message__workspace_id=profile.member.workspace_id,
            inbox_message__social_account_id=message.social_account_id,
            inbox_message__message_type="comment",
        )
        .order_by("-sent_at")
        .values_list("body", flat=True)[:50]
    )
    examples = list(dict.fromkeys(x[:260] for x in map(clean, replies) if x.strip() and "[removed]" not in x))
    post = message.related_post
    caption = ""
    if post and post.status == "published" and post.social_account_id == message.social_account_id:
        caption = post.platform_specific_caption or post.post.caption
    parent = message.parent_message
    parent_text = ""
    if (
        parent
        and parent.message_type == "comment"
        and parent.workspace_id == message.workspace_id
        and parent.social_account_id == message.social_account_id
    ):
        parent_text = parent.body
    return {
        "platform": message.platform,
        "voice_notes": clean(profile.instructions),
        "examples": examples[:10],
        "caption": clean(caption),
        "parent": clean(parent_text),
        "comment": clean(message.body),
    }
