"""Seed admin rows for the separately selectable Instagram session provider.

The platform choices were added in 0026. These rows keep the new option
manageable from Platform Visibility and Analytics Platform admin, while leaving
all existing SocialAccount and Meta credential rows untouched.
"""

from django.db import migrations


def seed_instagram_session_platform(apps, schema_editor):
    PlatformVisibility = apps.get_model("social_accounts", "PlatformVisibility")
    AnalyticsPlatformConfig = apps.get_model("social_accounts", "AnalyticsPlatformConfig")

    PlatformVisibility.objects.get_or_create(
        platform="instagram_session",
        defaults={"is_visible": True},
    )
    AnalyticsPlatformConfig.objects.get_or_create(
        platform="instagram_session",
        defaults={"is_enabled": True},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0006_alter_platformcredential_platform"),
        ("social_accounts", "0026_alter_analyticsplatformconfig_platform_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_instagram_session_platform, migrations.RunPython.noop),
    ]
