import logging

from django.db import IntegrityError, transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from kinovuzol.languages import TMDB_LANGUAGES

from .company_import import save_company_credits
from .credit_import import save_provider_credits
from .imdb_catalog import fill_local_imdb_card
from .landscape_images import keep_image_preferences
from .models import (
    MediaItem, MediaKind, MetadataProvider, Movie, MovieCollection, MovieProviderMetadata, TVShow, TVShowProviderMetadata,
)
from .tmdb import get_movie, get_tv_show


def queue_missing_movie_collection(collection_id):
    from .tasks import refresh_movie_collection

    if MovieCollection.objects.filter(pk=collection_id).exists():
        return
    try:
        refresh_movie_collection.delay(collection_id)
    except (OperationalError, RedisError):
        logging.getLogger(__name__).warning("Could not queue TMDB collection %s", collection_id)


def import_tmdb_tv_show(external_id, *, language):
    return _import_tmdb_media(
        TVShow, TVShowProviderMetadata, "show", MediaKind.TV_SHOW, get_tv_show, external_id, language
    )


def import_tmdb_movie(external_id, *, language):
    return _import_tmdb_media(
        Movie, MovieProviderMetadata, "movie", MediaKind.MOVIE, get_movie, external_id, language
    )


def _import_tmdb_media(model, card_model, relation, kind, fetch, external_id, language):
    cards = card_model.objects.select_related(relation).filter(
        provider=MetadataProvider.TMDB,
        external_id=str(external_id),
    )
    existing = cards.first()
    if existing is not None:
        return getattr(existing, relation), False

    updates, companies = _fetch_with_companies(fetch, external_id)
    # Для фильма базовый импорт не загружает титры. Полный импорт отметит готовность.
    # The basic movie import does not load credits. The full import marks it complete.
    card_fields = {**updates[language][0], "metadata_loaded": kind != MediaKind.MOVIE}
    try:
        with transaction.atomic():
            item = MediaItem.objects.create(kind=kind)
            media = model.objects.create(item=item)
            card = cards.create(
                provider=MetadataProvider.TMDB,
                external_id=str(external_id),
                **{relation: media},
                **card_fields,
            )
            for code, (_, translation_fields) in updates.items():
                card.translations.create(language=code, **translation_fields)
            save_company_credits(card, companies)
            fill_local_imdb_card(media, card.imdb_id)
            if collection_id := card_fields.get("tmdb_collection_id"):
                transaction.on_commit(lambda: queue_missing_movie_collection(collection_id))
    except IntegrityError:
        # При одновременном импорте уникальный индекс оставит одну карточку.
        # Транзакция откатит создание медиаобъекта второй попытки.
        # If imports run concurrently, the unique index allows only one provider card.
        # The losing transaction rolls back the media item it created.
        existing = cards.first()
        if existing is None:
            raise
        return getattr(existing, relation), False

    return media, True


def refresh_tmdb_tv_show(card, *, language, include_credits=False):
    _refresh_tmdb_media(card, get_tv_show, language, include_credits)


def refresh_tmdb_movie(card, *, language, include_credits=False):
    _refresh_tmdb_media(card, get_movie, language, include_credits)


def _refresh_tmdb_media(card, fetch, language, include_credits):
    credits = [] if include_credits else None
    updates, companies = _fetch_with_companies(fetch, int(card.external_id), credits=credits)
    card_fields = updates[language][0]
    if include_credits or not isinstance(card, MovieProviderMetadata):
        card_fields = {**card_fields, "metadata_loaded": True}
    with transaction.atomic():
        card = type(card).objects.select_for_update().get(pk=card.pk)
        card_fields = keep_image_preferences(card, card_fields)
        for field, value in card_fields.items():
            setattr(card, field, value)
        card.save(update_fields=card_fields)
        for code, (_, translation_fields) in updates.items():
            card.translations.update_or_create(language=code, defaults=translation_fields)
        save_company_credits(card, companies)
        if include_credits:
            save_provider_credits(card, credits)
        if collection_id := card_fields.get("tmdb_collection_id"):
            transaction.on_commit(lambda: queue_missing_movie_collection(collection_id))


def _fetch_with_companies(fetch, external_id, *, credits=None):
    companies = {}

    def fetch_language(external_id, *, language):
        if language == "en":
            return fetch(
                external_id, language=language, company_data=companies, credit_data=credits, include_images=True, include_videos=True,
            )
        return fetch(external_id, language=language)

    # Дожидаемся всех ответов перед записью, чтобы сбой не оставил неполную карточку.
    # Wait for all responses before writing so a failed request cannot leave a partial card.
    updates = {code: fetch_language(external_id, language=code) for code in TMDB_LANGUAGES}
    english_fields, _ = updates["en"]
    media_fields = {
        field: english_fields[field]
        for field in ("landscape_images", "logo_images", "video_records") if field in english_fields
    }
    for fields, _ in updates.values():
        fields.update(media_fields)
    return updates, companies
