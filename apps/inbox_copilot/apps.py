from django.apps import AppConfig
from django.db.models.signals import post_migrate


class InboxCopilotConfig(AppConfig):
    name = "apps.inbox_copilot"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        post_migrate.connect(register, sender=self)


def register(sender, **kwargs):
    from apps.common.background import register_recurring_task

    from .tasks import process_copilot

    register_recurring_task(process_copilot, repeat=15, verbose_name="process_copilot")
