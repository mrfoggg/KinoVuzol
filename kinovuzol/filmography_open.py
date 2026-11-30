from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.filmography import FILMOGRAPHY_TARGETS
from catalog.import_notifications import track_import
from catalog.models import FilmographyWork, MediaItem, MediaKind, Movie, TVShow
from catalog.tasks import queue_all_media_updates

from .provider_search import can_add_media


IMPORTABLE_WORKS = {
    FilmographyWork.Kind.MOVIE: (Movie, MediaKind.MOVIE, "client_movie_detail"),
    FilmographyWork.Kind.SHOW: (TVShow, MediaKind.TV_SHOW, "client_series_detail"),
}


def can_import_filmography_work(request, kind):
    model, _media_kind, _route = IMPORTABLE_WORKS[kind]
    return can_add_media(request, model) and (
        kind != FilmographyWork.Kind.SHOW or request.user.has_perms(("catalog.add_season", "catalog.add_episode"))
    )


def open_local_work(request, *, kind, provider, external_id, title, language, return_parameter, return_url=None):
    if not can_import_filmography_work(request, kind):
        raise PermissionDenied
    model, media_kind, route = IMPORTABLE_WORKS[kind]
    card_model, owner = FILMOGRAPHY_TARGETS[kind]
    matching_cards = card_model.objects.filter(provider=provider, external_id=external_id)
    created = False
    try:
        with transaction.atomic():
            card = matching_cards.first()
            if card is None:
                media = model.objects.create(item=MediaItem.objects.create(kind=media_kind))
                card = card_model.objects.create(
                    **{owner: media}, provider=provider, external_id=external_id, original_title=title,
                )
                created = True
    except IntegrityError:
        # При одновременном открытии уникальный ID оставляет одну карточку.
        # A unique provider ID keeps one card when the same work is opened concurrently.
        card = matching_cards.first()
        if card is None:
            messages.error(request, _("Не удалось добавить карточку. Повторите позже."))
            return redirect(request.get_full_path())

    media = getattr(card, owner)
    if created:
        try:
            result = queue_all_media_updates.delay(owner, [str(media.pk)], language)
        except (OperationalError, RedisError):
            messages.warning(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
        else:
            track_import(
                request, result, _("Все провайдеры"), media, bulk=True, staged=True,
                refresh_path=reverse(route, args=[media.pk]),
            )
    return redirect(reverse(route, args=[media.pk], query={return_parameter: return_url or request.get_full_path()}))
