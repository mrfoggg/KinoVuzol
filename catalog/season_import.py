import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from kinovuzol.languages import TMDB_LANGUAGES

from .landscape_images import keep_image_preferences
from .models import MediaItem, MediaKind, MetadataProvider, Season, SeasonProviderMetadata, TVShow, TVShowProviderMetadata
from .tmdb import TMDBSearchError, get_media_videos, get_season_posters, get_tv_seasons
from .tvdb import TVDBError, get_aired_season, get_aired_seasons


logger = logging.getLogger(__name__)


class TVDBSeasonMatchError(TVDBError):
    pass


def tmdb_season_assets(show_card, external_id, number):
    show_id = int(show_card.external_id)
    return {
        "poster_images": get_season_posters(show_id, number),
        "video_records": get_media_videos(
            f"tv/{show_id}/season/{number}", external_id, original_language=show_card.original_language,
        ),
    }


def import_tmdb_seasons(show_card, *, language, number=None):
    snapshots = {
        code: get_tv_seasons(int(show_card.external_id), language=code)
        for code in TMDB_LANGUAGES
    }
    primary = snapshots[language]
    expected_numbers = {key: entry[0] for key, entry in primary.items()}
    if any(
        {key: entry[0] for key, entry in snapshot.items()} != expected_numbers
        for snapshot in snapshots.values()
    ):
        raise TMDBSearchError(_("Номера сезонов в ответах TMDB для разных языков не совпали."))

    seasons = {
        external_id: (
            season_number,
            {**fields, **tmdb_season_assets(show_card, external_id, season_number)},
            {code: snapshot[external_id][2] for code, snapshot in snapshots.items()},
        )
        for external_id, (season_number, fields, _translation) in primary.items()
        if number is None or season_number == number
    }
    _save_seasons(show_card, seasons, TMDBSearchError, _("Сезоны TMDB конфликтуют с уже сохранёнными привязками."), skip_unconfirmed=number is None)


def import_tvdb_seasons(show_card, *, number=None):
    seasons = get_aired_seasons(int(show_card.external_id))
    if number is not None:
        seasons = {key: entry for key, entry in seasons.items() if entry[0] == number}
    _save_seasons(
        show_card, seasons, TVDBError, _("Сезоны TheTVDB конфликтуют с уже сохранёнными привязками."),
        skip_unconfirmed=number is None,
    )


def refresh_tvdb_season(card, show_card):
    external_id = int(card.external_id)
    number = card.season.number
    fields, translations = get_aired_season(int(show_card.external_id), external_id, number)
    _refresh_season(card, show_card, number, fields, translations, TVDBError,
                    _("Сезоны TheTVDB конфликтуют с уже сохранёнными привязками."))


def refresh_tmdb_season(card, show_card, *, language):
    external_id = int(card.external_id)
    number = card.season.number
    entries = {
        code: get_tv_seasons(int(show_card.external_id), language=code).get(external_id)
        for code in TMDB_LANGUAGES
    }
    conflict_message = _("Сезоны TMDB конфликтуют с уже сохранёнными привязками.")
    if any(entry is None or entry[0] != number for entry in entries.values()):
        raise TMDBSearchError(conflict_message)
    fields = {
        **entries[language][1],
        **tmdb_season_assets(show_card, external_id, number),
    }
    translations = {code: entry[2] for code, entry in entries.items()}
    _refresh_season(card, show_card, number, fields, translations, TMDBSearchError, conflict_message)


def _refresh_season(card, show_card, number, fields, translations, error_class, conflict_message):
    with transaction.atomic():
        # Не создаём новую карточку, если привязку изменили во время запроса к API.
        # Avoid creating a card if the link changed while the API request was in flight.
        TVShow.objects.select_for_update().get(pk=show_card.show_id)
        if not SeasonProviderMetadata.objects.filter(
            pk=card.pk, external_id=card.external_id, provider=show_card.provider,
            season__show_id=show_card.show_id, season__number=number,
        ).exists():
            raise error_class(conflict_message)
        _save_seasons(show_card, {card.external_id: (number, fields, translations)}, error_class, conflict_message)


def _save_seasons(show_card, incoming, error_class, conflict_message, *, skip_unconfirmed=False):
    try:
        with transaction.atomic():
            # Оба импорта берут одну блокировку, чтобы параллельное обновление не создало разные UUID.
            # Both imports acquire the same lock so concurrent updates cannot create different UUIDs.
            show = TVShow.objects.select_for_update().get(pk=show_card.show_id)
            # Задача могла получить прежнюю карточку до перепривязки сериала.
            # The task may have loaded the old card before the series was relinked.
            if not TVShowProviderMetadata.objects.filter(pk=show_card.pk, external_id=show_card.external_id).exists():
                raise error_class(conflict_message)
            by_number = {season.number: season for season in show.seasons.all()}
            cards = SeasonProviderMetadata.objects.select_for_update(of=("self",)).select_related("season").filter(season__show=show)
            current = {}
            reference = {}
            for card in cards:
                if card.provider == show_card.provider:
                    current[card.external_id] = card
                else:
                    reference[card.season.number] = card
            by_season_id = {card.season_id for card in current.values()}
            # Один провайдер может добавить сезон раньше другого. Проверяем совпадение
            # только при привязке карточек к сезону с одним и тем же номером.
            # One provider can add a season before the other. Check for a match only
            # when linking cards for a season with the same number.
            for external_id, (number, fields, translations) in incoming.items():
                card = current.get(str(external_id))
                season = by_number.get(number)
                if (card and card.season_id != getattr(season, "pk", None)) or (
                    season and season.pk in by_season_id and card is None
                ):
                    raise error_class(conflict_message)

                if season is not None and card is None:
                    counterpart = reference.get(number)
                    problem = ""
                    if counterpart is not None and not _season_matches(fields, counterpart):
                        problem = _("Сезон %(number)s: дата выхода или число эпизодов не совпадают либо неизвестны.")
                    elif counterpart is None and show_card.provider == MetadataProvider.TVDB:
                        problem = _("Сезон %(number)s уже есть, но данных для однозначной привязки недостаточно.")
                    if problem:
                        details = problem % {"number": number}
                        if not skip_unconfirmed:
                            if show_card.provider == MetadataProvider.TVDB:
                                logger.warning(
                                    "%s (show=%s, season=%s): %s "
                                    "[TheTVDB: air_date=%s, episode_count=%s; %s: air_date=%s, episode_count=%s]",
                                    show, show.pk, number, details, fields.get("air_date"), fields.get("episode_count"),
                                    getattr(counterpart, "provider", None), getattr(counterpart, "air_date", None),
                                    getattr(counterpart, "episode_count", None),
                                )
                                raise TVDBSeasonMatchError(details)
                            raise error_class(details)
                        logger.warning("%s #%s: %s", show_card.provider, show_card.external_id, details)
                        continue

                if season is None:
                    item = MediaItem.objects.create(kind=MediaKind.SEASON)
                    season = Season.objects.create(item=item, show=show, number=number)
                fields = {**fields, "metadata_loaded": True}
                if card is None:
                    card = SeasonProviderMetadata.objects.create(
                        season=season, provider=show_card.provider, external_id=str(external_id),
                        **fields,
                    )
                else:
                    fields = keep_image_preferences(card, fields)
                    for field, value in fields.items():
                        setattr(card, field, value)
                    card.save(update_fields=fields)
                for code, translation in translations.items():
                    card.translations.update_or_create(language=code, defaults=translation)
    except IntegrityError as error:
        raise error_class(conflict_message) from error


def _season_matches(fields, counterpart):
    episode_count = fields.get("episode_count")
    counts_known = episode_count is not None and counterpart.episode_count is not None
    if counts_known and episode_count != counterpart.episode_count:
        return False

    air_date = fields.get("air_date")
    if air_date is None or counterpart.air_date is None:
        return counts_known

    date_difference = abs(air_date - counterpart.air_date)
    if not date_difference:
        return True

    # Источники могут указать соседние даты премьеры. Допускаем разницу в один день,
    # только если оба источника подтверждают одинаковое ненулевое число эпизодов.
    # Providers may report premiere dates a day apart. Allow that difference only
    # when both providers report the same nonzero episode count.
    return date_difference == timedelta(days=1) and counts_known and episode_count > 0
