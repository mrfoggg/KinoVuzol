import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kinovuzol.settings")

app = Celery("jellytrack")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
