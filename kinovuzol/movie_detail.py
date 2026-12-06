from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, Max, Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.translation import get_language, gettext, gettext_lazy as _
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.episode_import import refresh_episode_gallery, refresh_episode_videos
from catalog.franchises import franchise_local_items
from catalog.imdb_ids import normalize_imdb_id
from catalog.imdb_seasons import season_imdb_averages
from catalog.tmdb_seasons import season_tmdb_ratings
from catalog.import_notifications import is_full_detail_get, page_refresh_pending, track_import
from catalog.models import (
    CastCredit, CompanyCredit, Episode, EpisodeProviderPreference, IMDbRating,
    MediaComment, MediaFranchise, MetadataProvider, Movie, MovieProviderPreference, Season, SeasonProviderMetadata,
    SeasonProviderPreference, SeriesProviderPreference, SiteSettings, TVShow, UserRating,
)
from catalog.rating_forms import display_rating, rating_limits
from catalog.production_countries import country_names
from catalog.tasks import queue_all_media_updates, queue_linked_media_updates
from catalog.tmdb import TMDBSearchError
from catalog.tvdb import LANGUAGE_CODES as TVDB_LANGUAGE_CODES, artwork_url
from catalog.viewing import (
    PLAN_OPERATIONS, parse_viewing_priority,
    CLIENT_VIEWING_OPERATIONS, CONTAINER_VIEWING_OPERATIONS, ViewingActionUnavailable, ViewingPlaybackActive, episode_air_date, episode_viewing_history,
    delete_season_episode_viewing, delete_viewing_session, episode_session_history, released_episodes, reset_viewing_history, season_viewing_history,
    series_viewing_history, unlink_viewing_attempt, update_episode_rewatch, update_viewing, viewing_state,
)
from integrations.models import jellyfin_item_url

from .catalog_progress import add_catalog_progress, catalog_progress
from .comments import MediaCommentForm, public_comments
from .image_urls import preview_image
from .client import add_metacritic_ratings, catalog_season_name, imdb_ids_for, individual_viewing_summaries, local_media_titles, visible_seasons
from .media_lists import list_controls
from .filmography_open import IMPORTABLE_WORKS
from .movie_collections import collection_groups
from .languages import LANGUAGES
from .media_recommendations import media_recommendations, open_recommendation
from .media_videos import gallery_videos
from .torrent_links import TorrentLinkForm


COVER_TEXT_FIELDS = ("title", "overview")
COVER_IMAGE_FIELDS = ("poster", "logo_images")
COVER_ARTWORK_FIELDS = (*COVER_IMAGE_FIELDS, "landscape_images")
PRIMARY_LANDSCAPE = "primary_landscape"
LOGOS_BY_LANGUAGE = "logos_by_language"
POSTERS_BY_LANGUAGE = "posters_by_language"
BANNER_DETAIL_FIELDS = ("release_date", "year", "runtime", "genres", "production_countries", "origin_countries", "original_title", "original_language")


FIELDS = {
    "poster": _("Постер"),
    "landscape_images": _("Горизонтальные изображения"),
    "logo_images": _("Логотипы"),
    "overview": _("Описание"),
    "title": _("Название"),
    "original_title": _("Оригинальное название"),
    "original_language": _("Язык оригинала"),
    "release_date": _("Дата премьеры"),
    "year": _("Год"),
    "runtime": _("Длительность, мин"),
    "budget": _("Бюджет"),
    "box_office": _("Кассовые сборы"),
    "genres": _("Жанры"),
    "production_countries": _("Страны производства"),
    "origin_countries": _("Страны происхождения"),
    "companies": _("Компании"),
    "credits": _("Титры"),
}

SEASON_FIELDS = {
    field: FIELDS[field] for field in (
        "poster", "landscape_images", "logo_images", "overview", "title", "release_date", "year", "companies", "credits",
    )
}
SEASON_FIELDS["episode_count"] = _("Количество эпизодов")
SEASON_FIELDS["episodes"] = _("Эпизоды")
SERIES_FIELDS = {field: label for field, label in FIELDS.items() if field not in {"runtime", "budget", "box_office"}}
SERIES_FIELDS.update(
    status=_("Статус сериала"),
    last_air_date=_("Дата последнего показа"),
    season_count=_("Количество сезонов"),
    episode_count=SEASON_FIELDS["episode_count"],
)
EPISODE_FIELDS = {
    field: FIELDS[field] for field in ("poster", "title", "overview", "release_date", "runtime", "credits")
}
EPISODE_FIELDS["poster"] = _("Кадр эпизода")
SINGLE_PROVIDER_FIELDS = (FIELDS.keys() | SEASON_FIELDS.keys() | SERIES_FIELDS.keys()) - {"landscape_images"}


CREDIT_ROLE_ICONS = {
    "director": "directing",
    "series director": "directing",
    "writer": "writing",
    "screenplay": "writing",
    "screenwriter": "writing",
    "director of photography": "camera",
    "cinematographer": "camera",
    "camera operator": "camera",
    "editor": "editing",
    "film editor": "editing",
    "sound designer": "sound",
    "sound editor": "sound",
    "composer": "music",
    "original music composer": "music",
    "music": "music",
}
CREDIT_DEPARTMENT_ICONS = {
    "directing": "directing",
    "writing": "writing",
    "camera": "camera",
    "editing": "editing",
    "sound": "sound",
    "music": "music",
}


def credit_placeholder_icon(credit, kind):
    if kind == "cast":
        return "acting"
    # Точная должность важнее отдела: например, композитор может числиться в отделе звука.
    # The specific job takes precedence: a composer may be listed in the sound department.
    return CREDIT_ROLE_ICONS.get(credit.job.strip().casefold()) or CREDIT_DEPARTMENT_ICONS.get(
        credit.department.strip().casefold(), "person",
    )


def gallery_values(records, *, tmdb_size, by_rating=False):
    images = []
    for record in records:
        if not isinstance(record, dict):
            continue
        image = preview_image(record.get("url"), record.get("thumbnail_url"), tmdb_size=tmdb_size)
        if image:
            rating = record.get("rating")
            images.append((image, rating if type(rating) in (int, float) else float("-inf")))
    if by_rating:
        images.sort(key=lambda entry: entry[1], reverse=True)
    return [image for image, _ in images]


def logo_matches_language(record, language):
    if not isinstance(record, dict):
        return False
    code = record.get("language")
    if code in (None, ""):
        return True
    if not isinstance(code, str):
        return False
    code = code.strip().lower().replace("_", "-").split("-", 1)[0]
    return code in ("", language, TVDB_LANGUAGE_CODES.get(language))


def logo_preferences_by_language(overrides):
    stored = overrides.get(LOGOS_BY_LANGUAGE)
    if isinstance(stored, dict):
        return stored.copy()

    # Старый выбор действовал для всех языков. Сохраняем его как отправную точку для каждого языка.
    # The old selection applied to every language. Keep it as the starting point for each one.
    legacy = {}
    if "logo_images" in overrides:
        legacy["providers"] = overrides["logo_images"]
    if overrides.get("primary_logos"):
        legacy["primary"] = overrides["primary_logos"]
    return {language: legacy.copy() for language, _ in LANGUAGES} if legacy else {}


def company_values(card):
    companies = {}
    for credit in card.company_credits.all():
        company = companies.setdefault(credit.company_card_id, {
            "name": credit.company_card.name,
            "detail_url": reverse("client_company_detail", args=[credit.company_card.company_id]),
            "roles": [],
            "logo": preview_image(credit.company_card.logo_url, tmdb_size="w185"),
        })
        role = credit.get_role_display()
        if credit.role == CompanyCredit.Role.UNKNOWN and credit.source_type:
            role = credit.source_type
        company["roles"].append(role)
    return list(companies.values())


def translated_values(card, language, fields):
    translations = {entry.language: entry for entry in card.translations.all()}
    preferred = [translations[code] for code in dict.fromkeys((language, "en")) if code in translations]
    return {
        field: next((getattr(entry, field) for entry in preferred if getattr(entry, field)), None)
        for field in fields
    }


def localized_logos(records, language):
    matches = [record for record in records if logo_matches_language(record, language)]
    matches.sort(key=lambda record: not (record.get("language") or "").strip())
    return gallery_values(matches, tmdb_size="w185")


def poster_gallery(records, default_url):
    images = gallery_values(records, tmdb_size="w342", by_rating=True)
    # Основной постер остаётся доступным, даже если его нет в галерее API.
    # Keep the primary poster available even when it is missing from the API gallery.
    if default_image := preview_image(default_url, tmdb_size="w342"):
        images.insert(0, default_image)
    posters = {}
    for image in images:
        posters.setdefault(image["url"], image)
    return list(posters.values())


def card_values(card, language, *, is_series=False):
    values = translated_values(card, language, ("title", "overview", "poster_path", "genres"))
    poster_path = values.pop("poster_path")
    values["genres"] = [genre["name"] for genre in values["genres"] or () if genre.get("name")]
    values["title"] = values["title"] or card.original_title
    values["poster"] = artwork_url(card.poster_url) if card.provider == MetadataProvider.TVDB else None
    if card.provider == MetadataProvider.TMDB and poster_path and poster_path.startswith("/"):
        size = "original" if is_series else "w342"
        values["poster"] = f"https://image.tmdb.org/t/p/{size}{quote(poster_path)}"
    premiere = card.first_air_date if is_series else card.release_date
    display_language = get_language() or language
    values.update(
        original_title=card.original_title,
        original_language=card.original_language,
        production_countries=list(country_names(card.production_countries, display_language).values())
        if card.origin_countries is not None else [],
        origin_countries=list(country_names(card.origin_countries or (), display_language).values()),
        release_date=premiere,
        year=premiere.year if premiere else None,
        landscape_images=gallery_values(card.landscape_images, tmdb_size="w300", by_rating=True),
        logo_images=localized_logos(card.logo_images, language),
        rating=card.vote_average,
        vote_count=card.vote_count,
        credits=list(card.cast_credits.all()),
        companies=company_values(card),
    )
    if is_series:
        values.update(
            poster=poster_gallery(card.poster_images, values["poster"]),
            status=card.get_status_display(),
            last_air_date=card.last_air_date,
            season_count=card.season_count,
            episode_count=card.episode_count,
        )
    else:
        values.update(runtime=card.runtime, budget=card.budget or None, box_office=card.box_office or None)
    return values


def screen_sources(movie, settings, language, *, is_series=False):
    priority = settings.tv_provider_priority if is_series else settings.movie_provider_priority
    cards = prioritized_cards(movie.provider_cards.all(), priority)
    sources = {
        card.provider: (card.get_provider_display(), card_values(card, language, is_series=is_series))
        for card in cards
    }

    imdb_card = getattr(movie.item, "imdb_card", None)
    imdb_ids = imdb_ids_for(movie.item, cards)
    if imdb_card:
        sources["imdb"] = ("IMDb", {
            "title": imdb_card.localized_title(language),
            "year": imdb_card.year,
            "original_title": imdb_card.metadata.get("originalTitle"),
            "runtime": imdb_card.metadata.get("runtimeMinutes"),
            "genres": imdb_card.metadata.get("genres"),
        })

    jellyfin_cards = list(movie.item.jellyfin_cards.all())
    if jellyfin_cards:
        sources["jellyfin"] = ("Jellyfin", {
            field: next((getattr(card, field) for card in jellyfin_cards if getattr(card, field)), None)
            for field in ("title", "year", "overview")
        })
    return sources, imdb_ids


def prioritized_cards(cards, provider_order):
    priority = {code: index for index, code in enumerate(provider_order)}
    return sorted(cards, key=lambda card: (priority.get(card.provider, len(priority)), card.provider))


def selected_banner_background(landscapes, providers, primary):
    pinned = next((
        (code, image) for code in providers for image in landscapes[code] if image["url"] == primary
    ), None)
    if pinned is not None:
        return pinned
    if providers:
        first_provider = providers[0]
        return first_provider, landscapes[first_provider][0]
    return None


def series_background_for_season(show, user, provider_order):
    galleries = {}
    for card in prioritized_cards(show.provider_cards.all(), provider_order):
        images = gallery_values(card.landscape_images, tmdb_size="w300", by_rating=True)
        if images:
            galleries[card.provider] = [preview_image(image["url"], tmdb_size="w780") for image in images]
    if not galleries:
        return ""

    overrides = SeriesProviderPreference.objects.filter(user=user, show=show).values_list(
        "providers_by_field", flat=True,
    ).first() or {}
    default = [next(iter(galleries))]
    selected = overrides.get("landscape_images", default)
    providers = [code for code in galleries if code in selected]
    if selected and not providers:
        providers = default
    background = selected_banner_background(galleries, providers, overrides.get(PRIMARY_LANDSCAPE, ""))
    return background[1]["thumbnail"] if background else ""


def season_navigation(show, user, settings, language, *, current=None, current_viewing=None):
    provider_order = settings.tv_provider_priority
    seasons = visible_seasons(show.seasons.all(), settings).order_by("number").prefetch_related(
        "provider_cards__translations", "episodes__provider_cards",
    )
    season_ids = [season.pk for season in seasons]
    personal = UserRating.objects.filter(user=user)
    own_ratings = dict(personal.filter(item_id__in=season_ids).values_list("item_id", "value"))
    episode_averages = dict(
        personal.filter(item__episode__season_id__in=season_ids).order_by()
        .values("item__episode__season_id").annotate(average=Avg("value"))
        .values_list("item__episode__season_id", "average")
    )
    imdb_ratings = season_imdb_averages(season_ids, provider_order)
    tmdb_ratings = season_tmdb_ratings(season_ids)
    maximum, places = rating_limits(settings.rating_scale)
    rank = {code: index for index, code in enumerate(provider_order)}
    today = timezone.localdate(timezone=ZoneInfo("Europe/Kyiv"))
    navigation = []
    for other in seasons:
        cards = prioritized_cards(other.provider_cards.all(), provider_order)
        label = str(other)
        title = catalog_season_name(other, cards, language, label)
        premiere = next((card.air_date for card in cards if card.air_date), None)
        episode_dates = [episode_air_date(episode, rank) for episode in other.episodes.all()]
        expected_count = max((card.episode_count or 0 for card in cards), default=0)
        known_dates = [date for date in episode_dates if date is not None]
        complete_schedule = bool(known_dates) and len(known_dates) == len(episode_dates) >= expected_count
        # У сезона нет отдельного статуса от провайдера, поэтому используем расписание его эпизодов.
        # Providers do not supply a separate season status, so use the season's episode schedule.
        started = (premiere is not None and premiere <= today) or any(date <= today for date in known_dates)
        has_future_episode = any(date > today for date in known_dates)
        if not started and (premiere or complete_schedule):
            production_status = _("Запланирован")
        elif started and has_future_episode:
            production_status = _("Выходит")
        elif started and complete_schedule:
            production_status = _("Завершён")
        else:
            production_status = _("Неизвестно")
        if other.pk == current and current_viewing is not None:
            viewing_status = current_viewing["status"]
            rewatch_status = current_viewing["rewatch_status"]
        else:
            status, rewatch = viewing_state(user, other, summary=False, include_rewatch=True)
            viewing_status = status.label
            rewatch_status = rewatch.label if rewatch else None
        navigation.append({
            "item_id": other.pk,
            "number": other.number,
            "personal_rating": display_rating(own_ratings.get(other.pk), settings.rating_scale),
            "rating_maximum": maximum,
            "rating_step": "0.1" if places else "1",
            "episode_average": display_rating(episode_averages.get(other.pk), settings.rating_scale, decimal_places=1),
            "imdb_rating": imdb_ratings.get(other.pk),
            "tmdb_rating": tmdb_ratings.get(other.pk),
            "label": label,
            "title": title,
            "year": premiere.year if premiere else None,
            "url": reverse("client_season_detail", args=[other.pk]),
            "current": other.pk == current,
            "viewing_status": viewing_status,
            "rewatch_status": rewatch_status,
            "production_status": production_status,
        })
    add_catalog_progress(user, navigation, settings)
    return navigation


def season_sources(season, settings, language):
    cards = prioritized_cards(season.provider_cards.all(), settings.tv_provider_priority)
    show_cards = {card.provider: card for card in season.show.provider_cards.all()}
    sources = {}
    for card in cards:
        values = translated_values(card, language, ("title", "overview", "poster_path"))
        if not (values["overview"] or "").strip():
            values["overview"] = next((entry.overview for entry in card.translations.all() if entry.overview.strip()), "")
        path = values.pop("poster_path")
        poster = artwork_url(card.poster_url)
        if card.provider == MetadataProvider.TMDB and path and path.startswith("/"):
            poster = f"https://image.tmdb.org/t/p/original{quote(path)}"
        show_card = show_cards.get(card.provider)
        values.update(
            poster=poster_gallery(card.poster_images, poster),
            release_date=card.air_date,
            year=card.air_date.year if card.air_date else None,
            episode_count=card.episode_count,
            landscape_images=gallery_values(card.landscape_images, tmdb_size="w300", by_rating=True),
            logo_images=localized_logos(show_card.logo_images, language) if show_card else [],
            credits=list(card.cast_credits.all()),
        )
        sources[card.provider] = (card.get_provider_display(), values)

    # У сезона нет собственных записей о компаниях, поэтому показываем компании сериала.
    # Seasons have no company credits of their own, so show those of the parent series.
    for provider, show_card in show_cards.items():
        if companies := company_values(show_card):
            _label, values = sources.setdefault(provider, (show_card.get_provider_display(), {}))
            values["companies"] = companies

    jellyfin_cards = list(season.item.jellyfin_cards.all())
    if jellyfin_cards:
        sources["jellyfin"] = ("Jellyfin", {
            field: next((getattr(card, field) for card in jellyfin_cards if getattr(card, field)), None)
            for field in ("title", "year", "overview")
        })
    return sources


def episode_still(card, size):
    if card.provider == MetadataProvider.TMDB and card.still_path.startswith("/"):
        return f"https://image.tmdb.org/t/p/{size}{quote(card.still_path)}"
    return artwork_url(card.still_path)


def episode_sources(episode, settings, language):
    cards = prioritized_cards(episode.provider_cards.all(), settings.tv_provider_priority)
    sources = {
        card.provider: (card.get_provider_display(), {
            **translated_values(card, language, ("title", "overview")),
            "poster": episode_still(card, "w780"),
            "release_date": card.air_date,
            "runtime": card.runtime,
            "rating": card.vote_average,
            "credits": list(card.cast_credits.all()),
        }) for card in cards
    }
    imdb_card = getattr(episode.item, "imdb_card", None)
    if imdb_card:
        sources["imdb"] = ("IMDb", {"title": imdb_card.localized_title(language)})
    jellyfin_card = next(iter(episode.item.jellyfin_cards.all()), None)
    if jellyfin_card:
        sources["jellyfin"] = ("Jellyfin", {"title": jellyfin_card.title, "overview": jellyfin_card.overview})
    return sources, imdb_ids_for(episode.item, cards)


def episode_source_links(episode, imdb_ids):
    links = []
    if any(card.provider == MetadataProvider.TMDB for card in episode.provider_cards.all()):
        show_card = next((card for card in episode.season.show.provider_cards.all()
                          if card.provider == MetadataProvider.TMDB and card.external_id), None)
        if show_card:
            show_id = quote(show_card.external_id, safe="")
            links.append({
                "label": show_card.get_provider_display(),
                "url": f"https://www.themoviedb.org/tv/{show_id}/season/{episode.season.number}/episode/{episode.number}",
            })
    imdb_id = next(filter(None, map(normalize_imdb_id, imdb_ids)), "")
    if imdb_id:
        links.append({"label": "IMDb", "url": f"https://www.imdb.com/title/{imdb_id}/"})
    return links


def season_episodes(season, user, settings, language, *, video_language):
    episodes = list(Episode.objects.filter(season=season).order_by("number").prefetch_related(
        "provider_cards__translations", "item__jellyfin_cards",
    ).select_related("item__trakt_card", "item__imdb_card"))
    item_ids = [episode.pk for episode in episodes]
    released_ids = {episode.pk for episode in released_episodes(episodes, settings.tv_provider_priority)}
    personal = dict(UserRating.objects.filter(user=user, item_id__in=released_ids).values_list("item_id", "value"))
    maximum, places = rating_limits(settings.rating_scale)
    provider_rank = {provider: index for index, provider in enumerate(settings.tv_provider_priority)}
    cards_by_episode = {
        episode.pk: prioritized_cards(episode.provider_cards.all(), settings.tv_provider_priority)
        for episode in episodes
    }
    imdb_ids = {episode.pk: imdb_ids_for(episode.item, cards_by_episode[episode.pk]) for episode in episodes}
    imdb_ratings = IMDbRating.objects.in_bulk({imdb_id for ids in imdb_ids.values() for imdb_id in ids})
    summaries = individual_viewing_summaries(user, item_ids)
    progress = catalog_progress(user, item_ids, settings)
    by_provider = {}
    local_rows = []
    show_card = tmdb_provider_card(season.show)
    original_language = show_card.original_language if show_card else ""
    for episode in episodes:
        jellyfin_card = min(episode.item.jellyfin_cards.all(), key=lambda card: card.pk, default=None)
        number_label = str(episode)
        trakt = getattr(episode.item, "trakt_card", None)
        tmdb_card = next((card for card in cards_by_episode[episode.pk] if card.provider == MetadataProvider.TMDB), None)
        shared = {
            "number_label": number_label,
            "calendar_air_at": (
                episode.calendar_air_at if settings.calendar_use_tvmaze and episode.calendar_air_date
                and episode.calendar_air_date == episode_air_date(episode, provider_rank) else None
            ),
            "item_id": episode.pk,
            "personal_rating": display_rating(personal.get(episode.pk), settings.rating_scale),
            "rating_maximum": maximum if episode.pk in released_ids else None,
            "rating_step": "0.1" if places else "1",
            "imdb_rating": next((
                imdb_ratings[imdb_id].average_rating for imdb_id in imdb_ids[episode.pk] if imdb_id in imdb_ratings
            ), None),
            "tmdb_rating": (tmdb_card.vote_average or None) if tmdb_card else None,
            "gallery_still_paths": tmdb_card.gallery_still_paths if tmdb_card else None,
            "videos": gallery_videos(tmdb_card.video_records, video_language, original_language) if tmdb_card else [],
            "detail_url": reverse("client_episode_detail", args=[episode.pk], query={"from_season": "1"}),
            "viewing": summaries[episode.pk],
            "watch_progress": progress.get(episode.pk),
            "jellyfin_card": jellyfin_card,
            "jellyfin_url": jellyfin_item_url(
                settings.jellyfin_base_url, jellyfin_card.external_id if jellyfin_card else None,
            ),
        }
        local_rows.append({
            **shared,
            "title": (jellyfin_card.title if jellyfin_card else "") or (trakt.title if trakt else "") or number_label,
            "overview": jellyfin_card.overview if jellyfin_card else "",
        })
        for card in cards_by_episode[episode.pk]:
            values = translated_values(card, language, ("title", "overview"))
            still = episode_still(card, "w300")
            by_provider.setdefault(card.provider, []).append({
                **shared, **values,
                "title": values["title"] or number_label,
                "still": still,
                "air_date": card.air_date,
                "runtime": card.runtime,
            })

    provider_order = dict.fromkeys((*settings.tv_provider_priority, *MetadataProvider.values))
    return {code: by_provider[code] for code in provider_order if code in by_provider}, local_rows


def season_source_links(season):
    links = []
    show_cards = list(season.show.provider_cards.all())
    season_providers = {card.provider for card in season.provider_cards.all()}
    series_label = gettext("Сериал")
    for card in show_cards:
        label = card.get_provider_display()
        if card.provider == MetadataProvider.TMDB and card.external_id:
            show_url = f"https://www.themoviedb.org/tv/{quote(card.external_id, safe='')}"
            if card.provider in season_providers:
                links.append({"label": label, "url": f"{show_url}/season/{season.number}"})
            else:
                links.append({"label": f"{label} · {series_label}", "url": show_url})
        elif card.provider == MetadataProvider.TVDB and (url := tvdb_source_url(card.source_url, "/series/")):
            if card.provider in season_providers:
                source = urlsplit(url)
                path = f"{source.path.rstrip('/')}/seasons/official/{season.number}"
                links.append({"label": label, "url": source._replace(path=path, query="", fragment="").geturl()})
            else:
                links.append({"label": f"{label} · {series_label}", "url": url})

    imdb_id = next(filter(None, map(normalize_imdb_id, imdb_ids_for(season.show.item, show_cards))), "")
    if imdb_id:
        links.append({"label": "IMDb", "url": f"https://www.imdb.com/title/{imdb_id}/episodes/?season={season.number}"})

    return links


def tvdb_source_url(value, path_prefix):
    try:
        source = urlsplit(value)
    except ValueError:
        return ""
    if source.scheme == "https" and source.netloc in {"thetvdb.com", "www.thetvdb.com"}:
        if source.path.startswith(path_prefix) and source.path != path_prefix:
            return value
    return ""


def screen_source_links(movie, imdb_ids, *, is_series=False):
    tmdb_kind, tvdb_kind = ("tv", "/series/") if is_series else ("movie", "/movies/")
    links = []
    for card in movie.provider_cards.all():
        if card.provider == MetadataProvider.TMDB and card.external_id:
            url = f"https://www.themoviedb.org/{tmdb_kind}/{quote(card.external_id, safe='')}"
        elif card.provider == MetadataProvider.TVDB and (source := tvdb_source_url(card.source_url, tvdb_kind)):
            url = source
        else:
            continue
        links.append({"label": card.get_provider_display(), "url": url})

    imdb_id = next(filter(None, map(normalize_imdb_id, imdb_ids)), "")
    if imdb_id:
        links.append({"label": "IMDb", "url": f"https://www.imdb.com/title/{imdb_id}/"})
    return links


def movie_ratings(sources, imdb_ids):
    providers = [
        {"code": code, "label": label, "rating": values["rating"], "vote_count": values.get("vote_count")}
        for code, (label, values) in sources.items() if values.get("rating") is not None
    ]
    ratings = IMDbRating.objects.in_bulk(imdb_ids)
    imdb_rating = next((ratings[imdb_id] for imdb_id in imdb_ids if imdb_id in ratings), None)
    if imdb_rating:
        providers.append({
            "code": "imdb", "label": "IMDb", "rating": imdb_rating.average_rating, "vote_count": imdb_rating.vote_count,
        })
    if imdb_ids:
        add_metacritic_ratings([{"imdb_ids": imdb_ids, "providers": providers}])
    for rating in providers:
        rating.setdefault("vote_count", None)
        rating["suffix"] = {"metacritic": " / 100", "rotten_tomatoes": "%"}.get(rating["code"], "")
    return providers


@login_required(login_url="client_login")
@require_http_methods(["GET", "POST"])
def movie_detail(request, movie_id):
    return render_media_detail(request, get_screen_detail(Movie, movie_id))


@login_required(login_url="client_login")
@require_http_methods(["GET", "POST"])
def series_detail(request, show_id):
    return render_media_detail(request, get_screen_detail(TVShow, show_id), is_series=True)


def get_screen_detail(model, media_id):
    return get_object_or_404(
        model.objects.select_related("item__imdb_card").prefetch_related(
            "provider_cards__translations",
            "item__jellyfin_cards",
            Prefetch(
                "provider_cards__cast_credits",
                queryset=CastCredit.objects.select_related("person_card"),
            ),
            Prefetch(
                "provider_cards__company_credits",
                queryset=CompanyCredit.objects.select_related("company_card").order_by(
                    "company_card__name", "company_card_id", "role",
                ),
            ),
        ),
        pk=media_id,
    )


@login_required(login_url="client_login")
@require_http_methods(["GET", "POST"])
def season_detail(request, season_id):
    season = get_object_or_404(
        Season.objects.select_related("show__item__imdb_card").prefetch_related(
            "show__item__jellyfin_cards", "show__provider_cards__translations",
            Prefetch(
                "show__provider_cards__company_credits",
                queryset=CompanyCredit.objects.select_related("company_card").order_by(
                    "company_card__name", "company_card_id", "role",
                ),
            ),
            "provider_cards__translations", "item__jellyfin_cards",
            Prefetch("provider_cards__cast_credits", queryset=CastCredit.objects.select_related("person_card")),
        ),
        pk=season_id,
    )
    return render_media_detail(request, season, is_season=True)


@login_required(login_url="client_login")
@require_http_methods(["GET", "POST"])
def episode_detail(request, episode_id):
    episode = get_object_or_404(
        Episode.objects.select_related("season__show__item__imdb_card", "item__imdb_card").prefetch_related(
            "season__show__provider_cards__translations", "season__show__item__jellyfin_cards",
            "provider_cards__translations", "item__jellyfin_cards",
            Prefetch("provider_cards__cast_credits", queryset=CastCredit.objects.select_related("person_card")),
        ),
        pk=episode_id,
    )
    if request.method == "POST" and request.POST.get("action") == "load_episode_gallery":
        return load_episode_gallery(request, episode)
    return render_media_detail(request, episode, is_episode=True)


def tmdb_provider_card(media):
    return next((card for card in media.provider_cards.all() if card.provider == MetadataProvider.TMDB), None)


def load_episode_gallery(request, episode):
    card, show_card = tmdb_provider_card(episode), tmdb_provider_card(episode.season.show)
    if not card or not show_card:
        raise Http404
    try:
        paths = refresh_episode_gallery(card, show_card, only_missing=True)
    except (ValueError, TMDBSearchError):
        paths = card.gallery_still_paths
    try:
        records = refresh_episode_videos(card, show_card, only_missing=True)
    except (ValueError, TMDBSearchError):
        records = card.video_records
    if paths is None and records is None:
        return HttpResponse(status=503)
    return render(request, "client/episode_gallery.html", {
        "episode_gallery_paths": paths,
        "episode_videos": gallery_videos(records, request.LANGUAGE_CODE, show_card.original_language),
    })


def media_detail_url(route, media_id, filmography_url=""):
    return reverse(route, args=[media_id], query={"from_filmography": filmography_url} if filmography_url else None)


def catalog_return_url(request, parameter, routes, fallback_anchor, *, allowed_anchors=()):
    candidate = request.GET.get(parameter, "")
    if not candidate.startswith("/") or not url_has_allowed_host_and_scheme(candidate, allowed_hosts=set()):
        return ""
    parts = urlsplit(candidate)
    try:
        match = resolve(parts.path)
    except Resolver404:
        return ""
    if match.url_name not in routes:
        return ""
    anchor = parts.fragment if parts.fragment in allowed_anchors else fallback_anchor
    return parts._replace(fragment=anchor).geturl()


def parent_refresh_paths(media, owner):
    if owner not in {"season", "episode"}:
        return []
    season = media if owner == "season" else media.season
    # Обновление сериала охватывает его сезоны и эпизоды, а обновление сезона — его эпизоды.
    # Updating a series covers its seasons and episodes, and updating a season covers its episodes.
    paths = [reverse("client_series_detail", args=[season.show_id])]
    if owner == "episode":
        paths.append(reverse("client_season_detail", args=[season.pk]))
    return paths


def uninitialized_media_providers(media, owner):
    cards = [
        card for card in media.provider_cards.all()
        if card.provider in MetadataProvider.values and card.external_id
    ]
    candidates = {card.provider for card in cards if not card.metadata_loaded}
    if owner == "show":
        # Базовая карточка из поиска уже содержит описание сериала. Если провайдер
        # сообщает о сезонах, их отсутствие означает, что нужен полный импорт.
        # A search result already includes the show's basic metadata. If the
        # provider reports seasons, missing season records still need a full import.
        expected = {card.provider for card in cards if card.season_count}
        if expected:
            loaded = SeasonProviderMetadata.objects.filter(
                season__show=media, provider__in=expected,
            ).values_list("provider", flat=True)
            candidates.update(expected.difference(loaded))
    if candidates and owner in {"season", "episode"}:
        season = media if owner == "season" else media.season
        candidates.intersection_update(card.provider for card in season.show.provider_cards.all())
        if owner == "episode":
            candidates.intersection_update(season.provider_cards.values_list("provider", flat=True))
    return sorted(candidates)


def series_personal_rating_average(ratings, show):
    season_ratings = dict(ratings.filter(item__season__show=show).values_list("item_id", "value"))
    episode_averages = (
        ratings.filter(item__episode__season__show=show)
        .exclude(item__episode__season_id__in=season_ratings)
        .order_by()
        .values("item__episode__season_id")
        .annotate(average=Avg("value"))
        .values_list("average", flat=True)
    )
    # Сезоны имеют одинаковый вес, независимо от количества оценённых эпизодов.
    # Seasons have equal weight regardless of how many episodes were rated.
    values = [*season_ratings.values(), *episode_averages]
    return sum(values) / len(values) if values else None


def media_personal_rating(user, media, scale):
    own_item = Q(item_id=media.pk)
    ratings = UserRating.objects.filter(user=user)
    average = None
    average_label = None
    if isinstance(media, Season):
        episodes = Q(item__episode__season=media)
        values = ratings.filter(own_item | episodes).aggregate(
            own=Max("value", filter=own_item), average=Avg("value", filter=episodes),
        )
        own_rating = values["own"]
        average = values["average"]
        average_label = _("Средняя оценка эпизодов")
    else:
        own_rating = ratings.filter(own_item).values_list("value", flat=True).first()
        if isinstance(media, TVShow):
            average = series_personal_rating_average(ratings, media)
            average_label = _("Средняя оценка сезонов")
    maximum, places = rating_limits(scale)
    return {
        "item_id": media.pk,
        "personal_rating": display_rating(own_rating, scale),
        "rating_maximum": maximum,
        "rating_step": "0.1" if places else "1",
        "average": display_rating(average, scale, decimal_places=1),
        "average_label": average_label,
    }


def media_group_links(media, language, *, is_series):
    cards = {card.provider: card for card in media.provider_cards.all()}
    collection_link = None
    tmdb_card = cards.get(MetadataProvider.TMDB)
    if not is_series and tmdb_card and tmdb_card.tmdb_collection_id:
        groups = collection_groups(language, collection_id=tmdb_card.tmdb_collection_id)
        if groups:
            collection = groups[0]
            collection_link = {
                "name": collection["name"],
                "url": reverse("client_movie_collections", fragment=f"collection-{collection['id']}"),
                "members": collection["movies"],
            }

    franchise_links = []
    tvdb_card = cards.get(MetadataProvider.TVDB)
    if tvdb_card:
        kind = "show" if is_series else "movie"
        franchises = [
            franchise for franchise in MediaFranchise.objects.order_by("name", "pk")
            if any(
                member["kind"] == kind and str(member["id"]) == tvdb_card.external_id
                for member in franchise.members
            )
        ]
        local = franchise_local_items([member for franchise in franchises for member in franchise.members])
        titles = {
            kind: local_media_titles(model, (item_id for (member_kind, _), item_id in local.items()
                                             if member_kind == kind), language)
            for kind, model in (("movie", Movie), ("show", TVShow))
        }
        for franchise in franchises:
            members = []
            for member in franchise.members:
                item_id = local.get((member["kind"], member["id"]))
                members.append({
                    **member,
                    "title": titles[member["kind"]].get(item_id) or member["title"],
                    "detail_url": reverse(IMPORTABLE_WORKS[member["kind"]][2], args=[item_id]) if item_id else "",
                })
            franchise_links.append({
                "name": franchise.name,
                "url": reverse("client_franchises", fragment=f"collection-{franchise.pk}"),
                "members": members,
            })
    return {"media_collection": collection_link, "media_franchises": franchise_links}


def render_media_detail(request, media, *, is_season=False, is_series=False, is_episode=False):
    has_poster_gallery = is_season or is_series
    if is_season:
        owner, preference_model, detail_type, field_labels = "season", SeasonProviderPreference, "season", SEASON_FIELDS
    elif is_episode:
        owner, preference_model, detail_type, field_labels = "episode", EpisodeProviderPreference, "episode", EPISODE_FIELDS
    elif is_series:
        owner, preference_model, detail_type, field_labels = "show", SeriesProviderPreference, "series", SERIES_FIELDS
    else:
        owner, preference_model, detail_type, field_labels = "movie", MovieProviderPreference, "movie", FIELDS
    preference_key = {"user": request.user, owner: media}
    return_to = catalog_return_url(request, "from_filmography", {"client_person_detail"}, "filmography-title")
    company_return_url = catalog_return_url(request, "from_company", {"client_company_detail"}, "company-works")
    calendar_return_url = catalog_return_url(request, "from_calendar", {"client_release_calendar"}, "")
    collection_return_url = catalog_return_url(request, "from_collection", {"client_movie_collections"}, "")
    franchise_return_url = catalog_return_url(request, "from_franchise", {"client_franchises"}, "")
    recommendations_kind = None if is_season or is_episode else "show" if is_series else "movie"
    recommendations_return_url = catalog_return_url(
        request, "from_recommendations", {"client_movie_detail", "client_series_detail"}, "tmdb-recommendations",
    ) if recommendations_kind else ""
    route = f"client_{detail_type}_detail"
    detail_url = (
        reverse(route, args=[media.pk], query={"from_company": company_return_url})
        if company_return_url else media_detail_url(route, media.pk, return_to)
    )
    if recommendations_return_url:
        detail_url = reverse(route, args=[media.pk], query={"from_recommendations": recommendations_return_url})
    season_return_url = ""
    if is_episode and request.GET.get("from_season") == "1":
        season_return_url = reverse("client_season_detail", args=[media.season_id])
        detail_url = reverse(route, args=[media.pk], query={"from_season": "1"})
    if calendar_return_url:
        detail_url = reverse(route, args=[media.pk], query={"from_calendar": calendar_return_url})
    if collection_return_url:
        detail_url = reverse(route, args=[media.pk], query={"from_collection": collection_return_url})
    if franchise_return_url:
        detail_url = reverse(route, args=[media.pk], query={"from_franchise": franchise_return_url})
    own_comment = MediaComment.objects.filter(user=request.user, item_id=media.pk).first()
    comment_submitted = request.method == "POST" and request.POST.get("action") == "save_media_comment"
    comment_form = MediaCommentForm(
        request.POST if comment_submitted else None,
        initial={
            "text": own_comment.text if own_comment else "",
            "visibility": "public" if own_comment and own_comment.is_public else "private",
        },
    )
    if comment_submitted and comment_form.is_valid():
        MediaComment.objects.update_or_create(
            user=request.user, item_id=media.pk,
            defaults={
                "text": comment_form.cleaned_data["text"],
                "is_public": comment_form.cleaned_data["visibility"] == "public",
            },
        )
        return redirect(detail_url)
    model = type(media)
    permission_model = model._meta.model_name
    viewing_operations = CONTAINER_VIEWING_OPERATIONS if is_season or is_series else CLIENT_VIEWING_OPERATIONS
    if request.method == "POST" and ("unlink_viewing" in request.POST or "unlink_viewing_group" in request.POST):
        group = "unlink_viewing_group" in request.POST
        attempt_id = request.POST["unlink_viewing_group" if group else "unlink_viewing"]
        if not (is_season or is_series or is_episode) or not (
            attempt_id.isascii() and attempt_id.isdecimal() and len(attempt_id) < 19
        ):
            raise Http404
        try:
            unlink_viewing_attempt(request.user, media, int(attempt_id), group=group)
        except ViewingPlaybackActive:
            messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
        except ViewingActionUnavailable as error:
            messages.warning(request, str(error))
        return redirect(f"{detail_url}#movie-viewing-history")
    if request.method == "POST" and ("delete_viewing_session" in request.POST or "delete_series_outside" in request.POST):
        outside = "delete_series_outside" in request.POST
        attempt_id = request.POST.get("delete_viewing_session", "")
        if not (is_season or is_series) or (outside and not is_series) or (not outside and not (
            attempt_id.isascii() and attempt_id.isdecimal() and len(attempt_id) < 19
        )):
            raise Http404
        try:
            delete_viewing_session(request.user, media, None if outside else int(attempt_id), outside=outside)
        except ViewingPlaybackActive:
            messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
        except ViewingActionUnavailable as error:
            messages.warning(request, str(error))
        return redirect(f"{detail_url}#movie-viewing-history")
    deletion = next((field for field in (
        "delete_outside_session_viewings", "delete_episode_viewing_group", "delete_episode_viewing",
    ) if field in request.POST), None)
    if request.method == "POST" and deletion:
        outside = deletion == "delete_outside_session_viewings"
        attempt_id = request.POST[deletion]
        if not (is_season or is_series or is_episode) or (not outside and not (
            attempt_id.isascii() and attempt_id.isdecimal() and len(attempt_id) < 19
        )):
            raise Http404
        season = media.season if is_episode else media
        if is_series and outside:
            try:
                season_id = UUID(attempt_id)
            except ValueError as error:
                raise Http404 from error
            season = get_object_or_404(media.seasons, pk=season_id)
        elif is_series:
            season = get_object_or_404(
                media.seasons, episodes__item__viewing_attempts__pk=attempt_id,
                episodes__item__viewing_attempts__user=request.user,
            )
        try:
            delete_season_episode_viewing(
                request.user, season, None if outside else int(attempt_id),
                group=deletion == "delete_episode_viewing_group", outside=outside,
                episode=media if is_episode else None,
            )
        except ViewingPlaybackActive:
            messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
        except ViewingActionUnavailable as error:
            messages.warning(request, str(error))
        return redirect(f"{detail_url}#movie-viewing-history")
    if request.method == "POST" and request.POST.get("action") in {"complete_rewatch", "undo_rewatch"}:
        if not is_episode:
            raise Http404
        try:
            update_episode_rewatch(
                request.user, media, undo=request.POST["action"] == "undo_rewatch",
                expected_state=request.POST.get("rewatch_state"),
            )
        except ViewingPlaybackActive:
            messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
        except ViewingActionUnavailable as error:
            messages.warning(request, str(error))
        return redirect(detail_url)
    if request.method == "POST" and request.POST.get("action") == "reset_viewing":
        try:
            reset_viewing_history(request.user, media)
        except ViewingPlaybackActive:
            messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
        except ViewingActionUnavailable as error:
            messages.warning(request, str(error))
        return redirect(detail_url)
    if request.method == "POST" and request.POST.get("action") == "update_viewing":
        operation = request.POST.get("viewing_operation")
        raw_priority = request.POST.get("priority") if operation in PLAN_OPERATIONS else None
        priority = parse_viewing_priority(raw_priority)
        if (
            operation not in viewing_operations
            or (raw_priority is not None and priority is None)
        ):
            messages.error(request, gettext("Недопустимое действие просмотра."))
        else:
            try:
                update_viewing(request.user, media, operation, priority=priority, watched_on=request.POST.get("watched_on"))
            except ViewingPlaybackActive:
                messages.warning(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
            except ViewingActionUnavailable as error:
                messages.warning(request, str(error))
        return redirect(detail_url)
    settings = SiteSettings.get_solo()
    language = (settings.default_metadata_language or request.LANGUAGE_CODE).lower().split("-", 1)[0]
    if recommendations_kind and request.method == "POST" and request.POST.get("action") == "open_recommendation":
        return open_recommendation(request, media, recommendations_kind, language)
    can_change = request.user.has_perm(f"catalog.change_{permission_model}")
    torrent_form = None
    if can_change:
        torrent_data = request.POST if request.method == "POST" and request.POST.get("action") == "add_torrent_link" else None
        torrent_form = TorrentLinkForm(torrent_data, prefix="torrent")
    if request.method == "POST" and request.POST.get("action") in {"add_torrent_link", "remove_torrent_link"}:
        if not can_change:
            raise PermissionDenied
        if request.POST["action"] == "remove_torrent_link":
            link_id = request.POST.get("torrent_link_id", "")
            if not (link_id.isascii() and link_id.isdecimal() and len(link_id) < 19):
                raise Http404
            get_object_or_404(media.item.torrent_links, pk=int(link_id)).delete()
            return redirect(f"{detail_url}#torrent-links")
        if torrent_form.is_valid():
            link = torrent_form.save(commit=False)
            link.item_id = media.pk
            link.save()
            return redirect(f"{detail_url}#torrent-links")
    invalid_torrent = torrent_form is not None and torrent_form.is_bound

    can_refresh_movie = can_change and (
        not (is_season or is_series) or request.user.has_perm("catalog.add_episode")
    ) and (not is_series or request.user.has_perm("catalog.add_season"))
    manual_refresh = request.method == "POST" and request.POST.get("action") == "refresh"
    if manual_refresh and not can_refresh_movie:
        raise PermissionDenied
    related_refresh_paths = parent_refresh_paths(media, owner)
    pending = page_refresh_pending(request) or any(
        page_refresh_pending(request, path=path) for path in related_refresh_paths
    )
    can_refresh_episode_media = is_season and can_refresh_movie and request.user.has_perm("catalog.change_episode")
    episode_media = manual_refresh and is_season and request.POST.get("refresh_episode_media") == "1"
    if episode_media and not can_refresh_episode_media:
        raise PermissionDenied
    if can_refresh_movie and not pending:
        initial_providers = (
            uninitialized_media_providers(media, owner) if is_full_detail_get(request) else []
        )
        if initial_providers:
            try:
                result = queue_linked_media_updates.delay(owner, str(media.pk), initial_providers, language)
            except (OperationalError, RedisError):
                messages.error(request, gettext("Очередь импорта недоступна. Проверьте подключение к Redis."))
            else:
                track_import(request, result, gettext("Все провайдеры"), media, bulk=True, staged=True, refresh_path=request.path)
                pending = True
    if manual_refresh and pending:
        return redirect(detail_url)

    if request.method == "POST" and not invalid_torrent and not comment_submitted:
        submitted_language = request.POST.get("poster_metadata_language") if has_poster_gallery else None
        if not submitted_language and request.POST.get("present_logo_images") == "1":
            submitted_language = request.POST.get("logo_metadata_language")
        if submitted_language in dict(LANGUAGES):
            language = submitted_language
    local_episodes = []
    if is_season:
        sources, imdb_ids = season_sources(media, settings, language), ()
        episode_groups, local_episodes = season_episodes(media, request.user, settings, language, video_language=request.LANGUAGE_CODE)
        for code, episodes in episode_groups.items():
            _label, values = sources.setdefault(code, (MetadataProvider(code).label, {}))
            values["episodes"] = episodes
    elif is_episode:
        sources, imdb_ids = episode_sources(media, settings, language)
    else:
        sources, imdb_ids = screen_sources(media, settings, language, is_series=is_series)
    company_query = urlencode({"from_media": reverse(route, args=[media.pk])})
    for _label, values in sources.values():
        for company in values.get("companies", ()):
            company["detail_url"] = f"{company['detail_url']}?{company_query}"
    trakt = getattr(media.item, "trakt_card", None)
    if trakt and not is_season:
        sources["trakt"] = ("Trakt", {"title": trakt.title, "year": trakt.year})
    available = {
        field: {
            code: (label, values[field]) for code, (label, values) in sources.items()
            if values.get(field) is not None and values[field] != "" and values[field] != []
        }
        for field in field_labels
    }
    if is_season:
        available["overview"] = {
            code: (label, values["overview"] or "") for code, (label, values) in sources.items()
            if "overview" in values and (code in MetadataProvider.values or values["overview"])
        }
    default_provider = next((code for code in sources if any(code in options for options in available.values())), None)
    defaults = {
        field: [default_provider] if default_provider in options else []
        for field, options in available.items()
    }

    fallback_fields = (*COVER_TEXT_FIELDS, "logo_images", "production_countries", "origin_countries")
    for field in field_labels if is_season or is_series or is_episode else fallback_fields:
        if not defaults[field] and available[field]:
            defaults[field] = [next(iter(available[field]))]

    if is_season and (options := available["overview"]):
        preferred = defaults["overview"][0]
        if not options[preferred][1]:
            defaults["overview"] = [next((code for code, (_, value) in options.items() if value), preferred)]

    landscapes = {
        code: [preview_image(image["url"], tmdb_size="w780") for image in images]
        for code, (_, images) in available.get("landscape_images", {}).items()
    }
    landscape_urls = {image["url"] for images in landscapes.values() for image in images}
    logos = {
        code: [image["url"] for image in images]
        for code, (_, images) in available.get("logo_images", {}).items()
    }
    posters = {
        code: {image["url"]: image for image in images}
        for code, (_, images) in available.get("poster", {}).items()
    } if has_poster_gallery else {}

    preferences = preference_model.objects.filter(**preference_key)
    if request.method == "POST" and not invalid_torrent and not comment_submitted:
        action = request.POST.get("action")
        save_preferences = action == "save" or (manual_refresh and request.POST.get("save_refresh_preview") == "1")
        with transaction.atomic():
            # Блокируем карточку фильма, чтобы сохранения из двух вкладок не затёрли настройки другого языка.
            # Lock the movie so saves from two tabs cannot overwrite another language's choices.
            model.objects.select_for_update().values_list("pk", flat=True).get(pk=media.pk)
            saved = preferences.first()
            saved_fields = saved.providers_by_field if saved else {}
            logos_by_language = logo_preferences_by_language(saved_fields)
            posters_by_language = saved_fields.get(POSTERS_BY_LANGUAGE, {}).copy()
            overrides = {}
            if save_preferences:
                updated_logos = {}
                for field, options in available.items():
                    if request.POST.get(f"present_{field}") != "1":
                        continue
                    submitted = set(request.POST.getlist(field))
                    selected = [code for code in options if code in submitted]
                    if field in SINGLE_PROVIDER_FIELDS:
                        selected = selected[:1]
                    if selected != defaults[field]:
                        if field == "logo_images":
                            updated_logos["providers"] = selected
                        else:
                            overrides[field] = selected
                primary_landscape = request.POST.get(PRIMARY_LANDSCAPE)
                if primary_landscape and (
                    primary_landscape in landscape_urls or primary_landscape == saved_fields.get(PRIMARY_LANDSCAPE)
                ):
                    overrides[PRIMARY_LANDSCAPE] = primary_landscape
                elif PRIMARY_LANDSCAPE not in request.POST and saved_fields.get(PRIMARY_LANDSCAPE):
                    overrides[PRIMARY_LANDSCAPE] = saved_fields[PRIMARY_LANDSCAPE]
                if request.POST.get("present_logo_images") == "1" and logos:
                    previous_logos = logos_by_language.get(language, {}).get("primary", {})
                    primary_logos = {
                        code: url for code, url in previous_logos.items() if code not in logos
                    }
                    for code, images in logos.items():
                        url = request.POST.get(f"primary_logo_{code}")
                        if url and (url in images or url == previous_logos.get(code)):
                            primary_logos[code] = url
                    if primary_logos:
                        updated_logos["primary"] = primary_logos
                    if updated_logos:
                        logos_by_language[language] = updated_logos
                    else:
                        logos_by_language.pop(language, None)
                if logos_by_language:
                    overrides[LOGOS_BY_LANGUAGE] = logos_by_language
                if has_poster_gallery and request.POST.get("present_poster") == "1":
                    previous_posters = posters_by_language.get(language, {})
                    primary_posters = {
                        code: url for code, url in previous_posters.items() if code not in posters
                    }
                    for code, images in posters.items():
                        url = request.POST.get(f"primary_poster_{code}")
                        if url and (url == previous_posters.get(code) or (url in images and url != next(iter(images)))):
                            primary_posters[code] = url
                    if primary_posters:
                        posters_by_language[language] = primary_posters
                    else:
                        posters_by_language.pop(language, None)
                if posters_by_language:
                    overrides[POSTERS_BY_LANGUAGE] = posters_by_language
            if overrides:
                preference_model.objects.update_or_create(**preference_key, defaults={"providers_by_field": overrides})
            elif save_preferences or action == "reset":
                preferences.delete()
        if manual_refresh:
            try:
                result = queue_all_media_updates.delay(owner, [str(media.pk)], language, episode_media=episode_media)
            except (OperationalError, RedisError):
                messages.error(request, gettext("Очередь импорта недоступна. Проверьте подключение к Redis."))
            else:
                track_import(request, result, gettext("Все провайдеры"), media, bulk=True, staged=True, refresh_path=request.path)
        return redirect(detail_url)

    saved = preferences.first()
    saved_overrides = saved.providers_by_field if saved else {}
    logo_preferences = logo_preferences_by_language(saved_overrides).get(language, {})
    saved_logos = logo_preferences.get("primary", {})
    saved_posters = saved_overrides.get(POSTERS_BY_LANGUAGE, {}).get(language, {})
    primary_logos = {
        code: url for code, images in logos.items()
        if isinstance(saved_logos, dict) and (url := saved_logos.get(code)) in images
    }
    primary_landscape = saved_overrides.get(PRIMARY_LANDSCAPE, "")
    saved_artwork_unavailable = (
        bool(primary_landscape and primary_landscape not in landscape_urls)
        or any(url not in logos.get(code, ()) for code, url in saved_logos.items())
        or any(url not in posters.get(code, ()) for code, url in saved_posters.items())
    )
    fields = []
    cover = {}
    active_landscapes = []
    cover_text = {}
    for field, options in available.items():
        if not options:
            continue
        if field == "logo_images":
            selected = logo_preferences.get("providers", defaults[field])
        else:
            selected = saved_overrides.get(field, defaults[field])
        # Пустой список означает, что пользователь намеренно скрыл все значения поля.
        # An empty list means the user intentionally hid all values for this field.
        if selected and not any(code in options for code in selected):
            selected = defaults[field]
        if field in SINGLE_PROVIDER_FIELDS:
            # В старых настройках могло быть несколько источников. Берём первый доступный по приоритету.
            # Older preferences could contain multiple sources. Use the first available one by priority.
            selected = [code for code in options if code in selected][:1]
        if field in COVER_TEXT_FIELDS:
            selected_code = next(iter(selected), "")
            cover_text[field] = {
                "selected": selected_code,
                "default": next(iter(defaults[field]), ""),
                "value": options[selected_code][1] if selected_code else "",
                "selected_label": options[selected_code][0] if selected_code else "",
                "options": [
                    {"code": code, "label": label, "value": value} for code, (label, value) in options.items()
                ],
            }
            continue
        if field == "landscape_images":
            active_landscapes = [code for code in options if code in selected]
        field_options = []
        for code, (label, value) in options.items():
            cover_url = ""
            poster_choices = []
            primary_poster = ""
            if field == "poster":
                if has_poster_gallery:
                    images = posters[code]
                    default_url = next(iter(images))
                    chosen_url = saved_posters.get(code)
                    if chosen_url not in images:
                        chosen_url = default_url
                    cover_url = images[chosen_url]["thumbnail"]
                    primary_poster = saved_posters.get(code, "")
                    poster_choices = [
                        {
                            **image, "value": "" if url == default_url and url != primary_poster else url,
                            "selected": url == chosen_url,
                        }
                        for url, image in images.items()
                    ]
                else:
                    cover_url = value
            elif field == "logo_images" and code in selected:
                cover["logo_images"] = primary_logos.get(code) or logos[code][0]
            if field == "credits":
                credits = {"cast": [], "crew": []}
                for credit in value:
                    kind = "crew" if credit.job or credit.department else "cast"
                    if not credit.person_card.photo_url:
                        credit.placeholder_icon = credit_placeholder_icon(credit, kind)
                    credits[kind].append(credit)
                value = credits
            if cover_url and code in selected:
                cover.setdefault(field, cover_url)
            field_options.append({
                "code": code, "label": label, "value": value, "selected": code in selected,
                "default": code in defaults[field], "cover_url": cover_url,
                "primary_logo": saved_logos.get(code, "") if field == "logo_images" else "",
                "poster_choices": poster_choices,
                "primary_poster": primary_poster,
            })
        fields.append({
            "name": field,
            "label": field_labels[field],
            "options": field_options,
            "visible": any(code in selected for code in options),
        })
    active_background = selected_banner_background(landscapes, active_landscapes, primary_landscape)
    if active_background:
        background_provider, background = active_background
        cover["landscape_images"] = background["thumbnail"]
    else:
        background_provider = ""

    # Подставляем фон сериала только при отсутствии картинок сезона. Явный выбор скрыть фон сохраняем.
    # Inherit the show background only when the season has no images. Respect an explicit choice to hide them.
    if is_season and not landscapes:
        cover["landscape_images"] = series_background_for_season(media.show, request.user, settings.tv_provider_priority)

    jellyfin_card = min(media.item.jellyfin_cards.all(), key=lambda card: card.pk, default=None)
    jellyfin_url = jellyfin_item_url(
        settings.jellyfin_base_url, jellyfin_card.external_id if jellyfin_card else None,
    )
    jellyfin_series_fallback = False
    if is_season and not jellyfin_url:
        parent_card = min(media.show.item.jellyfin_cards.all(), key=lambda card: card.pk, default=None)
        if parent_card:
            jellyfin_url = jellyfin_item_url(settings.jellyfin_base_url, parent_card.external_id)
            jellyfin_series_fallback = bool(jellyfin_url)
            jellyfin_card = parent_card
    heading = cover_text.get("title", {}).get("value")
    cover_artwork = {field["name"]: field for field in fields if field["name"] in COVER_ARTWORK_FIELDS}
    fields_by_name = {field["name"]: field for field in fields}
    credits_field = fields_by_name.get("credits")
    banner_names = (*BANNER_DETAIL_FIELDS, "episode_count") if is_season else BANNER_DETAIL_FIELDS
    series_summary_names = ("status", "last_air_date", "season_count", "episode_count") if is_series else ()
    banner_fields = [fields_by_name[name] for name in banner_names if name in fields_by_name]
    side_fields = [
        field for field in fields
        if field["name"] not in (*COVER_ARTWORK_FIELDS, *banner_names, *series_summary_names, "credits", "episodes")
    ]
    if is_season:
        average = season_imdb_averages([media.pk], settings.tv_provider_priority).get(media.pk)
        ratings = [{"label": _("Средняя оценка эпизодов IMDb"), "rating": average,
                    "vote_count": None}] if average is not None else []
        tmdb_rating = season_tmdb_ratings([media.pk]).get(media.pk)
        if tmdb_rating is not None:
            ratings.insert(0, {
                "label": _("Рейтинг TMDB"), "rating": tmdb_rating,
                "vote_count": None,
            })
        source_links = season_source_links(media)
        show_title = str(media.show)
        fallback_title = str(media)
    elif is_episode:
        ratings = movie_ratings(sources, imdb_ids)
        source_links = episode_source_links(media, imdb_ids)
        show_title = ""
        fallback_title = str(media)
    else:
        ratings = movie_ratings(sources, imdb_ids)
        source_links = screen_source_links(media, imdb_ids, is_series=is_series)
        show_title = ""
        fallback_title = _("Сериал") if is_series else _("Фильм")
    personal_rating = (
        media_personal_rating(request.user, media, settings.rating_scale)
        if not is_episode or released_episodes([media], settings.tv_provider_priority) else None
    )
    viewing = viewing_state(request.user, media)
    episode_history = episode_viewing_history(request.user, media) if is_season or is_series else []
    series_history = series_viewing_history(request.user, media, viewing, episode_history) if is_series else {}
    if is_episode:
        series_history = episode_session_history(request.user, media, viewing)
    seasons = []
    if is_season or is_series:
        seasons = season_navigation(
            media.show if is_season else media, request.user, settings, language,
            current=media.pk if is_season else None, current_viewing=viewing if is_season else None,
        )
    previous_url = next_url = ""
    if is_season:
        previous_url = next((entry["url"] for entry in reversed(seasons) if entry["number"] < media.number), "")
        next_url = next((entry["url"] for entry in seasons if entry["number"] > media.number), "")
    elif is_episode:
        episodes = media.season.episodes
        previous_id = episodes.filter(number__lt=media.number).order_by("-number").values_list("pk", flat=True).first()
        next_id = episodes.filter(number__gt=media.number).order_by("number").values_list("pk", flat=True).first()
        query = {"from_season": "1"} if season_return_url else None
        if previous_id:
            previous_url = reverse("client_episode_detail", args=[previous_id], query=query)
        if next_id:
            next_url = reverse("client_episode_detail", args=[next_id], query=query)
    is_fragment = (
        request.method == "GET" and request.headers.get("X-Media-Detail-Fragment") == "1"
    )
    tmdb_card = tmdb_provider_card(media)
    video_owner = media.season.show if is_episode else media.show if is_season else media
    original_card = tmdb_provider_card(video_owner) if video_owner is not media else tmdb_card
    media_videos = gallery_videos(
        tmdb_card.video_records, request.LANGUAGE_CODE, original_card.original_language if original_card else "",
    ) if tmdb_card else []
    gallery_paths = tmdb_card.gallery_still_paths if is_episode and tmdb_card else None
    torrent_links = list(media.item.torrent_links.all())
    template = "client/movie_detail.html" if is_fragment else "client/home.html"
    response = render(request, template, {
        "section": {"season": "client_seasons", "series": "client_series", "episode": "client_episodes", "movie": "client_movies"}[detail_type],
        "section_title": heading or fallback_title,
        "cover_fallback_title": fallback_title,
        "cover_show_title": show_title,
        "season_detail": is_season,
        "season_number": media.number if is_season else None,
        "series_detail": is_series,
        "episode_detail": is_episode,
        "episode_gallery_paths": gallery_paths,
        "episode_gallery_load": bool(
            is_episode and tmdb_card and original_card and not pending
            and (gallery_paths is None or tmdb_card.video_records is None)
        ),
        "episode_videos": media_videos if is_episode else [],
        "media_videos": media_videos if not is_episode else [],
        "episode_number_label": str(media) if is_episode and heading else "",
        "episode_breadcrumbs": [
            {"label": str(media.season.show), "url": reverse("client_series_detail", args=[media.season.show_id])},
            {"label": str(media.season), "url": reverse("client_season_detail", args=[media.season_id])},
        ] if is_episode else [],
        "parent_series_url": reverse("client_series_detail", args=[media.show_id]) if is_season else "",
        "season_episodes_field": fields_by_name.get("episodes"),
        "can_refresh_episode_media": can_refresh_episode_media,
        "season_navigation": seasons,
        "previous_detail_url": previous_url,
        "next_detail_url": next_url,
        "season_local_episodes": local_episodes,
        "movie_detail": True,
        **(media_group_links(media, language, is_series=is_series) if not is_season and not is_episode else {}),
        "own_comment": own_comment,
        "comment_form": comment_form,
        "public_comments": public_comments(request.user, media.pk),
        "filmography_return_url": return_to,
        "season_return_url": season_return_url,
        "company_return_url": company_return_url,
        "calendar_return_url": calendar_return_url,
        "collection_return_url": collection_return_url,
        "franchise_return_url": franchise_return_url,
        "recommendations_return_url": recommendations_return_url,
        "tmdb_recommendations": media_recommendations(request, media, recommendations_kind, language)
        if recommendations_kind else [],
        **list_controls(request, media.pk),
        "can_refresh_movie": can_refresh_movie,
        "page_refresh_pending": pending,
        "related_refresh_paths": related_refresh_paths,
        "media_admin_url": reverse(f"admin:catalog_{permission_model}_change", args=[media.pk]) if (
            request.user.is_staff and (can_change or request.user.has_perm(f"catalog.view_{permission_model}"))
        ) else "",
        "movie_viewing": viewing,
        "poster_watch_progress": catalog_progress(request.user, [media.pk], settings).get(media.pk),
        "personal_rating": personal_rating,
        "can_edit_viewing": True,
        "viewing_locked": viewing["live_playback"],
        "series_viewing_history": series_history,
        "season_viewing_history": season_viewing_history(viewing, episode_history) if is_season else None,
        "show_viewing_history": bool(
            viewing["completed"] or episode_history or series_history.get("outside") or viewing["history"]
        ),
        "jellyfin_movie_url": jellyfin_url,
        "jellyfin_card": jellyfin_card,
        "jellyfin_series_fallback": jellyfin_series_fallback,
        "movie_ratings": ratings,
        "movie_source_links": source_links,
        "torrent_links": torrent_links,
        "torrent_form": torrent_form,
        "show_torrent_links": bool(torrent_links or torrent_form is not None),
        "movie_banner_fields": banner_fields,
        "banner_dimming": settings if (
            settings.banner_dimming_enabled and not is_episode
            and settings.banner_dimming_start and settings.banner_dimming_strength
        ) else None,
        "banner_blur": settings if (
            settings.banner_blur_enabled and not is_episode
            and settings.banner_blur_start and settings.banner_blur_radius
        ) else None,
        "banner_badge_shadow": settings.banner_badge_shadow if not (is_season or is_episode) else 0,
        "banner_overview_shadow": settings.banner_overview_shadow if not (is_season or is_episode) else 0,
        "banner_overview_font_size": settings.banner_overview_font_size if (
            not (is_season or is_episode) and settings.banner_overview_font_size != 100
        ) else None,
        "banner_full_dimming": settings.banner_full_dimming if not is_episode else 0,
        "banner_full_blur": settings.banner_full_blur if not is_episode else 0,
        "series_summary_fields": [fields_by_name[name] for name in series_summary_names if name in fields_by_name],
        "movie_side_fields": side_fields,
        "movie_credits_field": credits_field,
        "movie_cover_artwork": cover_artwork,
        "poster_metadata_language": language,
        "movie_cover": cover,
        "cover_logos": logos,
        "logo_metadata_language": language,
        "cover_landscapes": landscapes,
        "cover_landscape_providers": [(code, sources[code][0]) for code in landscapes],
        "cover_landscape_provider": background_provider,
        "primary_landscape": primary_landscape,
        "saved_artwork_unavailable": saved_artwork_unavailable,
        "movie_cover_text": cover_text,
        "movie_providers": [(code, label) for code, (label, _) in sources.items()
                            if any(code in options for options in available.values())],
        "default_provider_label": sources[default_provider][0] if default_provider else "",
        "has_provider_preferences": bool(saved_overrides.keys() - {"rating", "vote_count"}),
    })
    if invalid_torrent or comment_submitted:
        response.status_code = 400
    patch_vary_headers(response, ("X-Media-Detail-Fragment",))
    return response
