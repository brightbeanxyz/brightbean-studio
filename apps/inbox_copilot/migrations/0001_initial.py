from django.db import migrations, models
from django.utils import timezone

from apps.common.encryption import EncryptedTextField


class Migration(migrations.Migration):
    initial = True
    dependencies = [("members", "0001_initial"), ("inbox", "0001_initial"), ("social_accounts", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="Profile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("member", models.OneToOneField(to="members.workspacemembership", on_delete=models.CASCADE)),
                ("secret", EncryptedTextField(editable=False, serialize=False)),
                ("accounts", models.ManyToManyField(to="social_accounts.socialaccount")),
                ("automatic", models.BooleanField(default=False)),
                ("instructions", models.CharField(max_length=400, blank=True)),
                ("enabled_at", models.DateTimeField(default=timezone.now)),
                ("daily_limit", models.PositiveSmallIntegerField(default=10)),
                ("day", models.DateField(null=True)),
                ("used", models.PositiveIntegerField(default=0)),
                ("pause", models.CharField(max_length=30, blank=True)),
                ("resume_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="Suggestion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("profile", models.ForeignKey(to="inbox_copilot.profile", on_delete=models.CASCADE)),
                ("message", models.ForeignKey(to="inbox.inboxmessage", on_delete=models.CASCADE)),
                ("state", models.CharField(max_length=20, default="queued", db_index=True)),
                ("body", EncryptedTextField(default="")),
                ("fingerprint", models.CharField(max_length=64)),
                ("changed", models.DateTimeField(auto_now=True)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=["profile", "message"], name="one_copilot_per_member_comment")
            ]},
        ),
    ]
