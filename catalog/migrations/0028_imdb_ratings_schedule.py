from django.db import migrations
from django.utils import timezone


TASK = "catalog.tasks.refresh_imdb_ratings"


def add_schedule(apps, schema_editor):
    db = schema_editor.connection.alias
    crontab = apps.get_model("django_celery_beat", "CrontabSchedule")
    periodic_task = apps.get_model("django_celery_beat", "PeriodicTask")
    schedule, _created = crontab.objects.using(db).get_or_create(
        timezone="Europe/Kyiv", hour="6", minute="0",
        day_of_week="*", day_of_month="*", month_of_year="*",
    )
    periodic_task.objects.using(db).get_or_create(
        name="IMDb: ежедневное обновление рейтингов",
        defaults={"task": TASK, "crontab": schedule, "expire_seconds": 3600},
    )
    changed = apps.get_model("django_celery_beat", "PeriodicTasks")

    changed.objects.using(db).update_or_create(ident=1, defaults={"last_update": timezone.now()})


def remove_schedule(apps, schema_editor):
    db = schema_editor.connection.alias
    apps.get_model("django_celery_beat", "PeriodicTask").objects.using(db).filter(task=TASK).delete()

    apps.get_model("django_celery_beat", "PeriodicTasks").objects.using(db).update_or_create(
        ident=1, defaults={"last_update": timezone.now()},
    )


class Migration(migrations.Migration):
    dependencies = [("catalog", "0027_imdb_catalog_card")]
    operations = [migrations.RunPython(add_schedule, remove_schedule)]
