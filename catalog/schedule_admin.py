from django.contrib import admin
from django_celery_beat import admin as beat_admin
from django_celery_beat import models
from unfold.admin import ModelAdmin, TabularInline


class PeriodicTaskInline(beat_admin.PeriodicTaskInline, TabularInline):
    pass


# Сохраняем формы и действия пакета, добавляя оформление Unfold.
# Keep the package's forms and actions and apply Unfold styling.
for model, base_admin in (
    (models.PeriodicTask, beat_admin.PeriodicTaskAdmin),
    (models.CrontabSchedule, beat_admin.CrontabScheduleAdmin),
    (models.IntervalSchedule, beat_admin.IntervalScheduleAdmin),
    (models.ClockedSchedule, beat_admin.ClockedScheduleAdmin),
    (models.SolarSchedule, beat_admin.SolarScheduleAdmin),
):
    admin.site.unregister(model)
    options = {"__module__": __name__}
    if base_admin.inlines:
        options["inlines"] = [PeriodicTaskInline]
    admin.site.register(model, type(base_admin.__name__, (base_admin, ModelAdmin), options))
