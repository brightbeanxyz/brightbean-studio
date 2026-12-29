from django.db import models
from django.utils import timezone

from apps.common.encryption import EncryptedTextField


class Profile(models.Model):
    member = models.OneToOneField("members.WorkspaceMembership", on_delete=models.CASCADE)
    secret = EncryptedTextField(editable=False, serialize=False)
    accounts = models.ManyToManyField("social_accounts.SocialAccount")
    automatic = models.BooleanField(default=False)
    instructions = models.CharField(max_length=400, blank=True)
    enabled_at = models.DateTimeField(default=timezone.now)
    daily_limit = models.PositiveSmallIntegerField(default=10)
    day = models.DateField(null=True)
    used = models.PositiveIntegerField(default=0)
    pause = models.CharField(max_length=30, blank=True)
    resume_at = models.DateTimeField(null=True)


class Suggestion(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
    message = models.ForeignKey("inbox.InboxMessage", on_delete=models.CASCADE)
    state = models.CharField(max_length=20, default="queued", db_index=True)
    body = EncryptedTextField(default="")
    fingerprint = models.CharField(max_length=64)
    changed = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["profile", "message"], name="one_copilot_per_member_comment")
        ]
