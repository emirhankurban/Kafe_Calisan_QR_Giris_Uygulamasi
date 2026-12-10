"""Kısıtlı "Ekran" grubunu oluşturur (karar R3).

Bu gruptaki hesap yalnızca QR ekranını ve QR yenileme ucunu açabilir.
"""

from django.db import migrations

SCREEN_GROUP = "Ekran"


def create_screen_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Group.objects.get_or_create(name=SCREEN_GROUP)


def remove_screen_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Group.objects.filter(name=SCREEN_GROUP).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0006_activity_from_logs"),
        ("auth", "__first__"),
    ]

    operations = [
        migrations.RunPython(create_screen_group, remove_screen_group),
    ]
