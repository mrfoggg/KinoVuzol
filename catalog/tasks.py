import logging
from urllib.error import HTTPError, URLError

from celery import chain, group, shared_task, states
from celery.result import result_from_tuple
from django.core.management import call_command
from django.db import OperationalError as DatabaseOperationalError
from django.utils import timezone
from django.utils.translation import gettext, override
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from .company_refresh import refresh_company_provider
from .episode_import import import_tmdb_episodes, import_tvdb_episodes, refresh_episode, refresh_episode_gallery, refresh_episode_videos
from kinovuzol.languages import TMDB_LANGUAGES

from .filmography import (
    load_person_filmography, load_tmdb_biography, load_tmdb_filmography_titles, load_tvdb_filmography_titles,
)
from .media_import import refresh_tmdb_movie, refresh_tmdb_tv_show
from .import_notifications import chain_status, parent_task_ids
from .imdb_catalog import fill_local_imdb_card
from .imdb_ids import normalize_imdb_id
from .provider_credentials import get_provider_credentials
from .provider_relink import RelinkError
from .imdb_provider_link import IMDbMatchUnavailable, attach_provider_card, link_provider_by_imdb, linked_imdb_id
from .models import CompanyProviderMetadata, JellyfinCard, MediaKind, Episode, Movie, MovieCollection, Season, TVShow, EpisodeProviderMetadata, MetadataProvider, MovieProviderMetadata, PersonProviderMetadata, SeasonProviderMetadata, SiteSettings, TVShowProviderMetadata
from .season_import import TVDBSeasonMatchError, import_tmdb_seasons, import_tvdb_seasons, refresh_tmdb_season, refresh_tvdb_season
from .omdb import OMDbAccessError, OMDbError, refresh_omdb_ratings
from .tmdb import TMDBSearchError, get_movie_collection, get_movie_collection_id
from .tvdb import TVDBError, TVDBInvalidSeasonEpisodes
from .tvdb_import import import_tvdb_movie, import_tvdb_series


@shared_task(bind=True, max_retries=3)
def refresh_tmdb_filmography_titles(self, person_card_id, language):
    run_import(self, language, load_tmdb_filmography_titles, person_card_id, language)


@shared_task(bind=True, max_retries=3)
def refresh_tvdb_filmography_titles(self, person_card_id, locale):
    run_import(self, locale, load_tvdb_filmography_titles, person_card_id)


def run_import(task, locale, operation, *args, **kwargs):
    with override(locale):
        try:
            return operation(*args, **kwargs)
        except DatabaseOperationalError as error:
            # PostgreSQL откатывает транзакцию при взаимной блокировке.
            # Повторяем импорт целиком после освобождения блокировок.
            if getattr(error.__cause__, "sqlstate", None) == "40P01":
                raise task.retry(exc=error, countdown=5 * 2 ** task.request.retries)
            raise
        except (TMDBSearchError, TVDBError) as error:
            cause = error.__cause__
            # Конфликт данных или неверный ключ повтором запроса не исправить.
            # Retrying cannot fix a data conflict or invalid credentials.
            if isinstance(cause, HTTPError):
                transient = cause.code == 429 or 500 <= cause.code <= 599
            else:
                transient = isinstance(cause, (TimeoutError, URLError))
            if transient:
                raise task.retry(exc=error, countdown=15 * 2 ** task.request.retries)
            raise


@shared_task(bind=True, max_retries=3)
def refresh_series_card(self, card_id, language, include_credits=False):
    card = TVShowProviderMetadata.objects.select_related("show").filter(pk=card_id).first()
    if card is None:
        return
    if card.provider == MetadataProvider.TMDB:
        run_import(self, language, refresh_tmdb_tv_show, card, language=language, include_credits=include_credits)
    else:
        run_import(self, language, import_tvdb_series, card.show, external_id=int(card.external_id), include_credits=include_credits)


@shared_task(bind=True, max_retries=3)
def load_series_seasons(self, card_id, language):
    card = TVShowProviderMetadata.objects.get(pk=card_id)
    if card.provider == MetadataProvider.TMDB:
        run_import(self, language, import_tmdb_seasons, card, language=language)
    else:
        run_import(self, language, import_tvdb_seasons, card)


def get_season_cards(season_card_id, show_card_id):
    show_card = TVShowProviderMetadata.objects.get(pk=show_card_id)
    season_card = SeasonProviderMetadata.objects.select_related("season").get(
        pk=season_card_id, provider=show_card.provider, season__show_id=show_card.show_id,
    )
    return season_card, show_card


@shared_task(bind=True, max_retries=3)
def refresh_season_card(self, season_card_id, show_card_id, language):
    cards = get_season_cards(season_card_id, show_card_id)
    if cards[0].provider == MetadataProvider.TMDB:
        run_import(self, language, refresh_tmdb_season, *cards, language=language)
    else:
        run_import(self, language, refresh_tvdb_season, *cards)


@shared_task(bind=True, max_retries=3)
def load_season_episodes(self, season_card_id, show_card_id, language, include_credits=False):
    cards = get_season_cards(season_card_id, show_card_id)
    if cards[0].provider == MetadataProvider.TMDB:
        run_import(self, language, import_tmdb_episodes, *cards, language=language, include_credits=include_credits)
    else:
        run_import(self, language, import_tvdb_episodes, *cards, include_credits=include_credits)


def enqueue_season_import(card, show_card, *, language):
    return enqueue_season_import_by_ids(card.pk, show_card.pk, language)


def enqueue_season_import_by_ids(card_id, show_card_id, language):
    args = (card_id, show_card_id, language)
    return chain(refresh_season_card.si(*args), load_season_episodes.si(*args, include_credits=True)).apply_async()


@shared_task(bind=True)
def load_series_episodes(self, card_id, language):
    card = TVShowProviderMetadata.objects.get(pk=card_id)
    season_ids = list(SeasonProviderMetadata.objects.filter(
        season__show_id=card.show_id, provider=card.provider,
    ).order_by("season__number").values_list("pk", flat=True))
    if not season_ids:
        return
    # Формируем группу после импорта сезонов, чтобы включить только что добавленные сезоны.
    # Build the group after importing seasons so it includes newly added seasons.
    return self.replace(group(load_season_episodes.si(pk, card_id, language, include_credits=True) for pk in season_ids))


def series_import_chain(card, language):
    steps = [refresh_series_card.si(card.pk, language, include_credits=True), load_series_seasons.si(card.pk, language)]
    steps.append(load_series_episodes.si(card.pk, language))
    return chain(*steps)


def enqueue_series_import(card, language):
    return series_import_chain(card, language).apply_async()


@shared_task(bind=True, max_retries=3)
def refresh_movie_card(self, card_id, language, include_credits=False):
    card = MovieProviderMetadata.objects.select_related("movie").filter(pk=card_id).first()
    if card is None:
        return
    if card.provider == MetadataProvider.TMDB:
        run_import(self, language, refresh_tmdb_movie, card, language=language, include_credits=include_credits)
    else:
        report = {}
        run_import(self, language, import_tvdb_movie, int(card.external_id), movie=card.movie,
                   include_credits=include_credits, report=report)
        return report


@shared_task(bind=True, max_retries=3)
def refresh_calendar_title(self, kind, card_id):
    from .calendar_updates import refresh_calendar_airtimes, series_release_dates

    checked_at = timezone.now()
    if kind == "movie":
        card = MovieProviderMetadata.objects.select_related("movie").filter(pk=card_id).first()
        if card is None:
            return
        previous_date = card.release_date
        if card.provider == MetadataProvider.TMDB:
            run_import(self, "en", refresh_tmdb_movie, card, language="en")
        else:
            run_import(self, "en", import_tvdb_movie, int(card.external_id), movie=card.movie)
        matching_card = MovieProviderMetadata.objects.filter(pk=card.pk, external_id=card.external_id)
        updated = matching_card.update(calendar_checked_at=checked_at)
        current_date = matching_card.values_list("release_date", flat=True).first()
        return {"updated": updated, "release_changed": bool(updated and previous_date != current_date)}

    card = TVShowProviderMetadata.objects.select_related("show").filter(pk=card_id).first()
    if card is None:
        return
    previous_dates = series_release_dates(card)
    if card.provider == MetadataProvider.TMDB:
        run_import(self, "en", refresh_tmdb_tv_show, card, language="en")
        run_import(self, "en", import_tmdb_seasons, card, language="en")
    else:
        run_import(self, "en", import_tvdb_series, card.show, external_id=int(card.external_id))
        run_import(self, "en", import_tvdb_seasons, card)
    seasons = SeasonProviderMetadata.objects.filter(
        season__show=card.show, provider=card.provider,
    ).select_related("season").order_by("season__number")
    warnings = 0
    for season in seasons:
        if card.provider == MetadataProvider.TMDB:
            run_import(self, "en", import_tmdb_episodes, season, card, language="en")
        else:
            try:
                run_import(self, "en", import_tvdb_episodes, season, card)
            except TVDBInvalidSeasonEpisodes:
                warnings += 1
    settings = SiteSettings.get_solo()
    airtime_warnings, airtimes_changed = (
        refresh_calendar_airtimes(card.show, settings.tv_provider_priority) if settings.calendar_use_tvmaze else (0, False)
    )
    warnings += airtime_warnings
    if not warnings:
        TVShowProviderMetadata.objects.filter(pk=card.pk, external_id=card.external_id).update(
            calendar_checked_at=checked_at,
        )
    return {
        "updated": 1, "warnings": warnings,
        "release_changed": airtimes_changed or previous_dates != series_release_dates(card),
    }


@shared_task
def refresh_calendar_tvmaze(show_id):
    from .calendar_updates import refresh_calendar_airtimes

    show = TVShow.objects.filter(pk=show_id).first()
    if show is None:
        return
    settings = SiteSettings.get_solo()
    if not settings.calendar_use_tvmaze:
        return
    warnings, changed = refresh_calendar_airtimes(show, settings.tv_provider_priority)
    return {"updated": int(changed), "warnings": warnings, "release_changed": changed}


@shared_task
def refresh_release_calendar(*, tvmaze_only=False):
    from .calendar_updates import calendar_update_targets, calendar_tvmaze_targets

    now = timezone.now()
    if tvmaze_only:
        targets = (("tv", show_id) for show_id in calendar_tvmaze_targets(now))
        dispatch_failed = False
    else:
        credentials = get_provider_credentials("TMDB_READ_ACCESS_TOKEN", "TVDB_API_KEY")
        targets = calendar_update_targets(now, credentials)
        dispatch_failed = not any(credentials.values())
    imports = []
    for kind, card_id in targets:
        if card_id is None:
            dispatch_failed = True
            continue
        try:
            if tvmaze_only:
                result = refresh_calendar_tvmaze.delay(card_id)
            else:
                result = refresh_calendar_title.delay(kind, card_id)
        except (OperationalError, RedisError):
            dispatch_failed = True
            break
        imports.append(result.as_tuple())
    return {"imports": imports, "stages": {}, "dispatch_failed": dispatch_failed}


@shared_task(bind=True, max_retries=3)
def refresh_movie_collection(self, collection_id, *, force=False):
    if not force and MovieCollection.objects.filter(pk=collection_id).exists():
        return
    snapshots = {}
    for language in TMDB_LANGUAGES:
        snapshots[language] = run_import(self, language, get_movie_collection, collection_id, language)
    MovieCollection.objects.update_or_create(pk=collection_id, defaults={"snapshots": snapshots})


@shared_task(bind=True, max_retries=3)
def scan_movie_collections(self):
    cards = MovieProviderMetadata.objects.filter(provider=MetadataProvider.TMDB)
    warnings = 0
    for pk, external_id in cards.filter(tmdb_collection_id__isnull=True).values_list("pk", "external_id").iterator():
        if not external_id.isascii() or not external_id.isdecimal() or not int(external_id):
            continue
        try:
            collection_id = run_import(self, "en", get_movie_collection_id, int(external_id))
        except TMDBSearchError as error:
            if not isinstance(error.__cause__, HTTPError) or error.__cause__.code != 404:
                raise
            warnings += 1
            logging.getLogger(__name__).warning("TMDB movie %s was not found during collection scan", external_id)
            continue
        if collection_id:
            cards.filter(pk=pk, external_id=external_id, tmdb_collection_id__isnull=True).update(
                tmdb_collection_id=collection_id,
            )
    collection_ids = cards.exclude(tmdb_collection_id=None).order_by().values_list("tmdb_collection_id", flat=True).distinct()
    return dispatch_collection_updates(collection_ids.iterator(), warnings=warnings)


@shared_task
def refresh_existing_movie_collections():
    linked = MovieProviderMetadata.objects.filter(provider=MetadataProvider.TMDB).values("tmdb_collection_id")
    collection_ids = MovieCollection.objects.filter(pk__in=linked).values_list("pk", flat=True)
    return dispatch_collection_updates(collection_ids.iterator())


@shared_task(bind=True, max_retries=3)
def refresh_franchise(self, list_id):
    from .franchises import refresh_tvdb_franchise

    run_import(self, "en", refresh_tvdb_franchise, list_id)


@shared_task(bind=True, max_retries=3)
def refresh_franchises(self):
    from .franchises import get_official_tvdb_list_ids

    list_ids = run_import(self, "en", get_official_tvdb_list_ids)
    return dispatch_group_updates(refresh_franchise, list_ids)


def dispatch_collection_updates(collection_ids, *, warnings=0):
    return dispatch_group_updates(refresh_movie_collection, collection_ids, warnings=warnings, force=True)


def dispatch_group_updates(task, group_ids, *, warnings=0, **kwargs):
    imports = []
    dispatch_failed = False
    for group_id in group_ids:
        try:
            result = task.delay(group_id, **kwargs)
        except (OperationalError, RedisError):
            dispatch_failed = True
            break
        imports.append(result.as_tuple())
    return {"imports": imports, "stages": {}, "dispatch_failed": dispatch_failed, "warnings": warnings}


@shared_task(ignore_result=True)
def schedule_provider_refresh(provider):
    language = "en"
    # Каждая карточка получает отдельную задачу. Ошибка одной не останавливает остальные.
    # Give each card its own task so one failure does not stop the others.
    series = TVShowProviderMetadata.objects.filter(provider=provider).values_list("pk", flat=True)
    for card_id in series.iterator():
        refresh_series_card.delay(card_id, language)
    movies = MovieProviderMetadata.objects.filter(provider=provider).values_list("pk", flat=True)
    for card_id in movies.iterator():
        refresh_movie_card.delay(card_id, language)


@shared_task
def queue_provider_series_imports(provider, card_ids, language):
    # Сохраняем ссылки на цепочки, чтобы админка дождалась каждой из них.
    # Keep references to the chains so the admin can wait for each one.
    cards = TVShowProviderMetadata.objects.filter(provider=provider, pk__in=card_ids)
    return dispatch_imports(cards, enqueue_series_import, language)


@shared_task
def queue_movie_imports(card_ids, language, provider=MetadataProvider.TMDB):
    cards = MovieProviderMetadata.objects.filter(provider=provider, pk__in=card_ids)
    return dispatch_imports(cards, enqueue_movie_refresh, language)


def enqueue_movie_refresh(card, language):
    return refresh_movie_card.delay(card.pk, language, include_credits=True)


def dispatch_imports(cards, enqueue, language):
    imports = []
    for card in cards.iterator():
        try:
            result = enqueue(card, language)
        except (OperationalError, RedisError):
            # Уже отправленные цепочки продолжат работу, даже если очередь стала недоступна.
            # Chains already queued will continue even if publishing further tasks fails.
            return {"imports": imports, "dispatch_failed": True}
        imports.append(result.as_tuple())
    return {"imports": imports, "dispatch_failed": False}



@shared_task(ignore_result=False)
def rebuild_imdb_search_index():
    call_command("build_imdb_search")


@shared_task
def refresh_imdb_ratings():
    call_command("import_imdb_ratings", refresh=True)


@shared_task(bind=True, max_retries=3)
def refresh_episode_card(self, card_id, language):
    card = EpisodeProviderMetadata.objects.select_related("episode__season").get(pk=card_id)
    run_import(
        self, language, refresh_episode, card.episode, card.provider, int(card.external_id),
        include_credits=True, expected_card_id=card.pk,
    )


@shared_task(bind=True, max_retries=3)
def refresh_tmdb_episode_gallery(self, card_id, language):
    card = EpisodeProviderMetadata.objects.select_related("episode__season").filter(
        pk=card_id, provider=MetadataProvider.TMDB,
    ).first()
    if card is None:
        return
    show_card = TVShowProviderMetadata.objects.filter(
        show_id=card.episode.season.show_id, provider=MetadataProvider.TMDB,
    ).first()
    if show_card:
        run_import(self, language, refresh_episode_gallery, card, show_card)
        run_import(self, language, refresh_episode_videos, card, show_card)


@shared_task(bind=True)
def refresh_season_episode_galleries(self, season_id, language):
    card_ids = list(EpisodeProviderMetadata.objects.filter(
        episode__season_id=season_id, provider=MetadataProvider.TMDB,
    ).order_by("episode__number").values_list("pk", flat=True))
    if card_ids:
        return self.replace(group(refresh_tmdb_episode_gallery.si(card_id, language) for card_id in card_ids))

@shared_task
def queue_hierarchy_imports(owner, provider, card_ids, language):
    if owner == "episode":
        cards = EpisodeProviderMetadata.objects.filter(provider=provider, pk__in=card_ids)
        return dispatch_imports(cards, lambda card, lang: refresh_episode_card.delay(card.pk, lang), language)
    cards = SeasonProviderMetadata.objects.filter(provider=provider, pk__in=card_ids).select_related("season")
    show_cards = dict(TVShowProviderMetadata.objects.filter(
        provider=provider, show_id__in=cards.values("season__show_id"),
    ).values_list("show_id", "pk"))
    return dispatch_imports(cards, lambda card, lang: enqueue_season_import_by_ids(
        card.pk, show_cards.get(card.season.show_id), lang,
    ), language)


BULK_MEDIA_MODELS = {"show": TVShow, "movie": Movie, "season": Season, "episode": Episode}


@shared_task(bind=True, max_retries=3, throws=(TVDBSeasonMatchError,))
def update_media_from_provider(self, owner, media_id, provider, language, jellyfin_id=None, *, episode_media=False):
    media = BULK_MEDIA_MODELS[owner].objects.filter(pk=media_id).first()
    if media is None:
        return
    card = media.provider_cards.filter(provider=provider).first()
    show_card = None
    if owner in {"season", "episode"}:
        season = media if owner == "season" else media.season
        show_card = season.show.provider_cards.filter(provider=provider).first()
        if not show_card:
            return
        if owner == "episode" and not season.provider_cards.filter(provider=provider).exists():
            return
    if card is None:
        try:
            if owner == "season":
                if provider == MetadataProvider.TMDB:
                    run_import(self, language, import_tmdb_seasons, show_card, language=language, number=media.number)
                else:
                    run_import(self, language, import_tvdb_seasons, show_card, number=media.number)
            else:
                jellyfin = JellyfinCard.objects.filter(pk=jellyfin_id, item_id=media.pk).first() if jellyfin_id else None
                trakt = getattr(media.item, "trakt_card", None)
                provider_ids = jellyfin.provider_ids if jellyfin else trakt.provider_ids if trakt else {}
                external_id = provider_ids.get(provider, "")
                if external_id.isascii() and external_id.isdecimal() and 0 < len(external_id) <= 18 and int(external_id):
                    run_import(
                        self, language, attach_provider_card, media, provider, int(external_id), language,
                        jellyfin_imdb_id=normalize_imdb_id(provider_ids.get("imdb")),
                    )
                elif not jellyfin and trakt and (trakt_imdb := normalize_imdb_id(provider_ids.get("imdb"))) and not linked_imdb_id(media):
                    run_import(self, language, fill_local_imdb_card, media, trakt_imdb, include_rating=False)
                    if linked_imdb_id(media):
                        run_import(self, language, link_provider_by_imdb, media, provider, language=language)
                elif linked_imdb_id(media, include_jellyfin=bool(jellyfin)):
                    run_import(
                        self, language, link_provider_by_imdb, media, provider, language=language,
                        include_jellyfin=bool(jellyfin),
                    )
        except IMDbMatchUnavailable:
            # У провайдера может не быть записи с этим IMDb ID.
            return
        card = media.provider_cards.filter(provider=provider).first()
        if card is None:
            return

    if owner == "show":
        return self.replace(series_import_chain(card, language))
    if owner == "season":
        args = (card.pk, show_card.pk, language)
        steps = [refresh_season_card.si(*args), load_season_episodes.si(*args, include_credits=True)]
        if episode_media and provider == MetadataProvider.TMDB:
            steps.append(refresh_season_episode_galleries.si(media_id, language))
        return self.replace(chain(*steps))
    if owner == "episode":
        return self.replace(refresh_episode_card.si(card.pk, language))
    return self.replace(refresh_movie_card.si(card.pk, language, include_credits=True))


@shared_task(bind=True, max_retries=3)
def update_person_from_provider(self, person_id, card_id, provider, language):
    card = PersonProviderMetadata.objects.get(pk=card_id, person_id=person_id, provider=provider)
    run_import(self, language, update_person_filmography, card, language)


def update_person_filmography(card, language):
    added, existing = load_person_filmography(card)
    if card.provider == MetadataProvider.TMDB:
        load_tmdb_biography(card, language)
        if added or existing:
            for code in TMDB_LANGUAGES:
                if code != "en":
                    load_tmdb_filmography_titles(card.pk, code)
    elif added or existing:
        load_tvdb_filmography_titles(card.pk)
    PersonProviderMetadata.objects.filter(
        pk=card.pk, provider=card.provider, external_id=card.external_id,
    ).update(filmography_loaded=True)


@shared_task
def queue_person_updates(person_id, provider_cards, language):
    return dispatch_provider_updates(update_person_from_provider, person_id, provider_cards, language)


@shared_task(bind=True, max_retries=3)
def update_company_from_provider(self, company_id, card_id, provider, language):
    card = CompanyProviderMetadata.objects.get(pk=card_id, company_id=company_id, provider=provider)
    run_import(self, language, refresh_company_provider, card, language)


@shared_task
def queue_company_updates(company_id, provider_cards, language):
    return dispatch_provider_updates(update_company_from_provider, company_id, provider_cards, language)


def dispatch_provider_updates(task, owner_id, provider_cards, language):
    imports = []
    stages = {}
    dispatch_failed = False
    for card_id, provider in provider_cards:
        try:
            result = task.delay(owner_id, card_id, provider, language)
        except (OperationalError, RedisError):
            dispatch_failed = True
        else:
            imports.append(result.as_tuple())
            stages[result.id] = provider
    return {"imports": imports, "stages": stages, "dispatch_failed": dispatch_failed}


@shared_task
def queue_all_media_updates(owner, media_ids, language, *, episode_media=False):
    batch = dispatch_media_updates(((owner, media_id) for media_id in media_ids), language, episode_media=episode_media)
    if JellyfinCard.objects.filter(item_id__in=media_ids).exists():
        try:
            result = check_jellyfin_links.delay(media_ids)
        except (OperationalError, RedisError):
            batch["dispatch_failed"] = True
        else:
            batch["imports"].append(result.as_tuple())
            batch["stages"][result.id] = "Jellyfin"
    return batch


@shared_task
def check_jellyfin_links(media_ids):
    from integrations.jellyfin_import import JellyfinImportError, jellyfin_library_item

    settings = SiteSettings.get_solo()
    logger = logging.getLogger(__name__)
    warnings = 0
    links = JellyfinCard.objects.filter(item_id__in=media_ids).values_list("pk", "item_id")
    for external_id, item_id in links.iterator():
        try:
            row = jellyfin_library_item(settings, external_id)
        except JellyfinImportError as error:
            # При сбое Jellyfin прерываем проверку, чтобы не повторять запрос для каждой связи.
            # Stop the check on a Jellyfin error to avoid repeating the request for each link.
            logger.warning("Jellyfin %s (%s): %s", external_id, item_id, error)
            return {"warnings": warnings + 1}
        if row is None:
            logger.warning("Jellyfin %s: связанный айтем %s отсутствует в библиотеке", external_id, item_id)
            warnings += 1
    return {"warnings": warnings}


@shared_task
def queue_linked_media_updates(owner, media_id, providers, language):
    return dispatch_media_updates(((owner, media_id),), language, providers=providers)


@shared_task
def queue_trakt_metadata(jobs, language):
    return dispatch_media_updates(jobs, language)


def dispatch_media_updates(jobs, language, *, providers=MetadataProvider.values, episode_media=False):
    imports = []
    stages = {}
    failed = False
    for owner, media_id in jobs:
        for provider in providers:
            try:
                options = {"episode_media": True} if episode_media and owner == "season" and provider == MetadataProvider.TMDB else {}
                result = update_media_from_provider.delay(owner, media_id, provider, language, **options)
            except (OperationalError, RedisError):
                failed = True
            else:
                imports.append(result.as_tuple())
                stages[result.id] = provider
    if imports:
        try:
            result = refresh_imdb_ratings_after_updates.delay(list(imports))
        except (OperationalError, RedisError):
            failed = True
        else:
            imports.append(result.as_tuple())
            stages[result.id] = "IMDb"
    return {"imports": imports, "stages": stages, "dispatch_failed": failed}


@shared_task(bind=True, max_retries=2880)
def refresh_imdb_ratings_after_updates(self, imports, refresh=True):
    # Ждём завершения и успешных, и неудачных веток. Успешные импорты
    # могут сохранить новые IMDb ID, даже если другой провайдер вернул ошибку.
    for saved_result in imports:
        result = result_from_tuple(saved_result, app=self.app)
        if chain_status(result, parent_task_ids(result)) not in states.READY_STATES:
            raise self.retry(countdown=30)
    call_command("import_imdb_ratings", refresh=refresh)


@shared_task(ignore_result=False)
def refresh_series_omdb_ratings(imdb_ids, language):
    with override(language):
        failed = 0
        for imdb_id in imdb_ids:
            try:
                refresh_omdb_ratings(imdb_id)
            except OMDbAccessError:
                raise
            except OMDbError:
                failed += 1
        if failed:
            raise OMDbError(gettext("Не удалось обновить оценки OMDb для части сериалов."))


@shared_task(bind=True, max_retries=3)
def fill_search_result_providers(self, owner, media_id, language):
    media = BULK_MEDIA_MODELS[owner].objects.filter(pk=media_id).first()
    if media is None or not (imdb_id := linked_imdb_id(media)):
        return

    if not hasattr(media.item, "imdb_card"):
        run_import(self, language, fill_local_imdb_card, media, imdb_id)
    for provider in MetadataProvider.values:
        if media.provider_cards.filter(provider=provider).exists():
            continue
        try:
            run_import(self, language, link_provider_by_imdb, media, provider, language=language)
        except IMDbMatchUnavailable:
            continue
        except (RelinkError, TMDBSearchError, TVDBError) as error:
            logging.getLogger(__name__).warning(
                "Автопривязка %s для %s %s: %s", provider, owner, media_id, error,
            )


@shared_task(ignore_result=False)
def refresh_jellyfin_library(language):
    from integrations.jellyfin_import import import_jellyfin_library

    with override(language):
        ids = import_jellyfin_library()
    batch = dispatch_imports(JellyfinCard.objects.filter(pk__in=ids).select_related("item"),
                             enqueue_jellyfin_item, language)
    if batch["imports"]:
        try:
            result = refresh_imdb_ratings_after_updates.delay(list(batch["imports"]), refresh=False)
        except (OperationalError, RedisError):
            batch["dispatch_failed"] = True
        else:
            batch["imports"].append(result.as_tuple())
    return batch


def enqueue_jellyfin_item(card, language):
    owner = "show" if card.item.kind == MediaKind.TV_SHOW else "movie"
    return update_jellyfin_item.delay(owner, str(card.pk), str(card.item_id), language)


@shared_task(bind=True, max_retries=2880)
def update_jellyfin_item(self, owner, jellyfin_id, media_id, language, imports=None, lookup_repeated=False):
    media = BULK_MEDIA_MODELS[owner].objects.filter(pk=media_id).first()
    if media is None:
        return

    if imports is None:
        imports = [
            update_media_from_provider.delay(owner, media_id, provider, language, jellyfin_id).as_tuple()
            for provider in MetadataProvider.values
        ]
    # Проверяем состояние дочерних задач через Redis и освобождаем воркер между проверками.
    for saved in imports:
        result = result_from_tuple(saved, app=self.app)
        if chain_status(result, parent_task_ids(result)) not in states.READY_STATES:
            raise self.retry(args=(owner, jellyfin_id, media_id, language, imports, lookup_repeated), countdown=5)

    imdb_id = linked_imdb_id(media, include_jellyfin=True)
    if imdb_id and not lookup_repeated:
        # Один провайдер мог вернуть IMDb ID уже после старта второго.
        missing = [
            provider for provider, saved in zip(MetadataProvider.values, imports)
            if result_from_tuple(saved, app=self.app).successful()
            and not media.provider_cards.filter(provider=provider).exists()
        ]
        if missing:
            followups = [
                update_media_from_provider.delay(owner, media_id, provider, language, jellyfin_id).as_tuple()
                for provider in missing
            ]
            raise self.retry(args=(owner, jellyfin_id, media_id, language, imports + followups, True), countdown=5)

    warnings = 0
    with override(language):
        if imdb_id:
            fill_local_imdb_card(media, imdb_id, include_rating=False)
            if get_provider_credentials("OMDB_API_KEY")["OMDB_API_KEY"]:
                try:
                    refresh_omdb_ratings(imdb_id)
                except OMDbError as error:
                    warnings += 1
                    logging.getLogger(__name__).warning("OMDb %s: %s", imdb_id, error)

        from integrations.jellyfin_import import link_jellyfin_children

        card = JellyfinCard.objects.filter(pk=jellyfin_id, item_id=media_id).first()
        if owner == "show" and card:
            warnings += link_jellyfin_children(card)

    # Частичный результат сохраняем отдельно от сбоя задачи Celery.
    for saved in imports:
        result = result_from_tuple(saved, app=self.app)
        if not result.successful():
            warnings += 1
        elif isinstance(result.result, dict):
            warnings += result.result.get("warnings", 0)
    return {"warnings": warnings}


@shared_task
def refresh_jellyfin_viewing(profile_id, user_id, types, language):
    from integrations.jellyfin_viewing import import_jellyfin_viewing

    with override(language):
        return import_jellyfin_viewing(profile_id, user_id, types)
