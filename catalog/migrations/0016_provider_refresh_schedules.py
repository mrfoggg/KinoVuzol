import json

from django.db import migrations


def add_schedules(apps, schema_editor):
    crontab = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task = apps.get_model("django_celery_beat", "PeriodicTask")
    db = schema_editor.connection.alias
    for provider, hour in (("TMDB", "4"), ("TheTVDB", "5")):
        schedule, _ = crontab.objects.using(db).get_or_create(
            timezone="Europe/Kyiv", hour=hour, minute="0",
            day_of_week="*", day_of_month="*", month_of_year="*",
        )
        periodic_task.objects.using(db).get_or_create(
            name=provider,
            defaults={
                "task": "catalog.tasks.schedule_provider_refresh",
                "args": json.dumps(["tmdb" if provider == "TMDB" else "tvdb"]),
                "crontab": schedule,
                "expire_seconds": 3600,
            },
        )


def remove_schedules(apps, schema_editor):
    model = apps.get_model("django_celery_beat", "PeriodicTask")
    model.objects.using(schema_editor.connection.alias).filter(
        name__in=("TMDB", "TheTVDB"), task="catalog.tasks.schedule_provider_refresh",
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0015_tvdb_seasons"),
        ("django_celery_beat", "0020_periodictask_beat_periodic_enabled_idx"),
    ]
    operations = [migrations.RunPython(add_schedules, remove_schedules)]
