from django.contrib import messages
from django.utils.translation import get_language, gettext
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from kinovuzol.languages import TMDB_LANGUAGES

from . import tmdb, tvdb
from .filmography import load_person_filmography, load_tmdb_biography
from .import_notifications import track_import
from .models import MetadataProvider
from .tasks import refresh_tmdb_filmography_titles, refresh_tvdb_filmography_titles


def refresh_person_filmography(request, cards, *, biography_language=None):
    for card in cards:
        try:
            added, existing = load_person_filmography(card)
        except (tmdb.TMDBSearchError, tvdb.TVDBError, ValueError) as error:
            messages.add_message(request, messages.ERROR, f"{card.get_provider_display()} · {error}")
            continue
        messages.add_message(
            request, messages.SUCCESS,
            gettext("%(provider)s — добавлено записей: %(added)s, уже было: %(existing)s.")
            % {"provider": card.get_provider_display(), "added": added, "existing": existing},
        )
        if biography_language and card.provider == MetadataProvider.TMDB:
            try:
                load_tmdb_biography(card, biography_language)
            except tmdb.TMDBSearchError as error:
                messages.error(request, f"{card.get_provider_display()} · {error}")
        if added or existing:
            queue_filmography_titles(request, card)


def queue_filmography_titles(request, card):
    if card.provider == MetadataProvider.TMDB:
        tasks = [
            (refresh_tmdb_filmography_titles, (str(card.pk), language))
            for language in TMDB_LANGUAGES if language != "en"
        ]
    else:
        tasks = [(refresh_tvdb_filmography_titles, (str(card.pk), get_language()))]

    queued = False
    for task, args in tasks:
        try:
            result = task.delay(*args)
        except (OperationalError, RedisError):
            messages.error(
                request, gettext("Очередь импорта недоступна. Проверьте подключение к Redis."),
            )
            break
        track_import(request, result, card.get_provider_display(), gettext("Названия в фильмографии"))
        queued = True
    if queued:
        messages.success(
            request, gettext("Переводы названий загружаются в фоне."),
            extra_tags="import-queued",
        )
