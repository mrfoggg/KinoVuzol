from urllib.parse import quote
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, Subquery
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError


from catalog.models import JellyfinCard, Episode, IMDbRating, MediaListEntry, MetacriticRating, MetadataProvider, Movie, Season, SiteSettings, TVShow, UserRating, ViewingAttempt, ViewingStatus
from catalog.models import (
    RECENT_SEASON_INTERVAL_MAX, CommentPreference, RecentEpisodeDate, RecentEpisodePreference,
    SeasonProviderTranslation, media_title,
)
from catalog.imdb_seasons import season_imdb_averages
from catalog.production_countries import country_names, normalize_country
from catalog.tmdb_seasons import season_tmdb_ratings
from catalog.rating_forms import display_rating, rating_limits
from catalog.import_notifications import page_refresh_pending, track_import
from catalog.tasks import queue_trakt_metadata
from catalog.trakt_import import TraktImportError, import_export, metadata_jobs, read_export
from catalog.tvdb import artwork_url
from catalog.viewing import jellyfin_viewings, live_playback_items, partial_playback_items, series_viewing_summaries, status_fields, viewing_decisions, viewing_plans, viewing_state, viewing_statuses

from .catalog_progress import add_catalog_progress
from .comments import show_public_comments
from .directory import DIRECTORIES, directory_context, directory_merge_action, merge_directory_rows
from .provider_search import add_person_search_result, add_search_result, provider_search_context
from .series_filters import CompanyFilter, PersonFilter, ProductionStatusFilter, SeriesRatingFilter, TitleYearFilter
from .series_sorting import table_sorting
from .sort_preferences import SORT_ACTIONS, save_catalog_sort, sort_preference_view


class ClientLoginForm(AuthenticationForm):
    error_messages = {
        "invalid_login": _("Проверьте имя пользователя и пароль."),
        "inactive": _("Этот аккаунт отключён."),
    }


class ClientLoginView(LoginView):
    template_name = "client/login.html"
    authentication_form = ClientLoginForm
    redirect_authenticated_user = True
    next_page = "client_home"


SECTIONS = {
    "client_series": _("Сериалы"),
    "client_seasons": _("Сезоны"),
    "client_episodes": _("Эпизоды"),
    "client_movies": _("Фильмы"),
    **DIRECTORIES,
    "client_settings": _("Настройки"),
    "client_account": _("Кабинет"),
}


def title_aliases(cards):
    for card in cards:
        original_title = getattr(card, "original_title", "")
        if original_title:
            yield original_title
        for translation in card.translations.all():
            if translation.title:
                yield translation.title


def imdb_ids_for(item, cards):
    imdb_card = getattr(item, "imdb_card", None)
    ids = [imdb_card.imdb_id] if imdb_card else []
    return tuple(dict.fromkeys([*ids, *(card.imdb_id for card in cards if card.imdb_id)]))


def add_imdb_ratings(rows):
    # Загружаем оценки одним запросом. Сначала проверяем прямую привязку IMDb,
    # затем идентификаторы из карточек в порядке приоритета провайдеров.
    # Load ratings in one query and prefer the direct IMDb link over provider IDs.
    ratings = IMDbRating.objects.in_bulk({imdb_id for row in rows for imdb_id in row.get("imdb_ids", ())})
    for row in rows:
        if "imdb_ids" not in row:
            continue
        row["imdb_rating"] = None
        for imdb_id in row["imdb_ids"]:
            if imdb_id in ratings:
                row["imdb_rating"] = ratings[imdb_id].average_rating
                row["providers"].append({
                    "code": "imdb", "label": "IMDb", "rating": row["imdb_rating"],
                })
                break


def add_metacritic_ratings(rows):
    ratings = MetacriticRating.objects.in_bulk({imdb_id for row in rows for imdb_id in row.get("imdb_ids", ())})
    for row in rows:
        for code, label, field in (
            ("metacritic", "Metacritic", "score"),
            ("rotten_tomatoes", "Rotten Tomatoes", "rotten_tomatoes_score"),
        ):
            score = next((
                getattr(ratings[imdb_id], field) for imdb_id in row.get("imdb_ids", ())
                if imdb_id in ratings and getattr(ratings[imdb_id], field) is not None
            ), None)
            if score is not None:
                row["providers"].append({"code": code, "label": label, "rating": score})


def series_catalog(request, company_filter, person_filter, **options):
    return title_catalog(request, TVShow, company_filter, person_filter, **options)


def movies_catalog(request, company_filter, person_filter, **options):
    return title_catalog(request, Movie, company_filter, person_filter, **options)


def title_catalog(request, model, company_filter, person_filter, *, include_viewing, item_ids=None, settings=None):
    is_movie = model is Movie
    settings = settings or SiteSettings.get_solo()
    language = settings.default_metadata_language or request.LANGUAGE_CODE
    provider_order = settings.movie_provider_priority if is_movie else settings.tv_provider_priority
    priority = {provider: index for index, provider in enumerate(provider_order)}
    ratings = UserRating.objects.filter(user=request.user, item_id=OuterRef("pk"))
    items = model.objects.all()
    if item_ids is not None:
        items = items.filter(pk__in=item_ids)
    items = company_filter.apply(person_filter.apply(filter_jellyfin(items, request.GET))).select_related("item__imdb_card", "item__trakt_card").annotate(
        personal_rating=Subquery(ratings.values("value")[:1]),
    ).order_by("pk").prefetch_related("provider_cards__translations", "item__jellyfin_cards")
    rating_maximum, rating_places = rating_limits(settings.rating_scale)
    cards_by_item = {
        series.pk: sorted(series.provider_cards.all(), key=lambda card: (
            priority.get(card.provider, len(priority)), card.provider,
        ))
        for series in items
    }
    summaries = (
        individual_viewing_summaries(request.user, cards_by_item)
        if is_movie else series_viewing_summaries(request.user, cards_by_item, provider_order)
    ) if include_viewing else {}
    rows = []
    for series in items:
        cards = cards_by_item[series.pk]
        title = ""
        poster = ""
        premiere = None
        for card in cards:
            translations = {entry.language: entry for entry in card.translations.all()}
            preferred = (translations.get(language), translations.get("en"))
            title = title or next((entry.title for entry in preferred if entry and entry.title), "") or card.original_title
            premiere = premiere or (card.release_date if is_movie else card.first_air_date)
            if card.provider == MetadataProvider.TMDB:
                path = next(
                    (entry.poster_path for entry in preferred if entry and entry.poster_path.startswith("/")),
                    "",
                )
                if path:
                    poster = poster or f"https://image.tmdb.org/t/p/w342{quote(path)}"
            elif card.provider == MetadataProvider.TVDB:
                poster = poster or artwork_url(card.poster_url)
        imdb_card = getattr(series.item, "imdb_card", None)
        jellyfin_card = next(iter(series.item.jellyfin_cards.all()), None)
        rows.append({
            "detail_url": reverse("client_movie_detail" if is_movie else "client_series_detail", args=[series.pk]),
            "title": title or (imdb_card.localized_title(language) if imdb_card else str(series)),
            "imdb_ids": imdb_ids_for(series.item, cards),
            "production_statuses": {} if is_movie else {card.provider: card.status for card in cards},
            "countries": {
                country for card in cards for country in (*card.production_countries, *(card.origin_countries or ()))
            },
            "title_aliases": tuple(title_aliases(cards)),
            "release_date": premiere,
            "added_at": series.item.added_at,
            "year": premiere.year if premiere else (imdb_card.year if imdb_card else None) or (jellyfin_card.year if jellyfin_card else None),
            "has_jellyfin": jellyfin_card is not None,
            "poster": poster,
            "providers": [
                {
                    "code": card.provider,
                    "label": card.get_provider_display(),
                    "rating": card.vote_average if card.provider == MetadataProvider.TMDB else None,
                }
                for card in cards
            ],
            "tmdb_rating": next((card.vote_average for card in cards if card.provider == MetadataProvider.TMDB), None),
            "personal_rating": display_rating(series.personal_rating, settings.rating_scale),
            "rating_maximum": rating_maximum,
            "rating_step": "0.1" if rating_places else "1",
            "viewing": summaries.get(series.pk),
            "item_id": series.pk,
        })
    return sorted(rows, key=lambda row: row["title"].casefold())


def individual_viewing_summaries(user, item_ids):
    result = ViewingAttempt.Result
    histories = {}
    for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=item_ids).order_by("-ended_at", "-pk"):
        histories.setdefault(attempt.item_id, []).append(attempt)

    plans = viewing_plans(user, item_ids)
    decisions = viewing_decisions(user, item_ids)
    imported = jellyfin_viewings(user, item_ids)
    live = live_playback_items(user, item_ids)
    partial = partial_playback_items(user, item_ids)
    summaries = {}
    for item_id in item_ids:
        attempts = histories.get(item_id, ())
        finished = [attempt for attempt in attempts if attempt.result == result.COMPLETE]
        active = item_id in live or any(attempt.result == result.ACTIVE for attempt in attempts)
        cancelled = not active and bool(attempts) and attempts[0].result == result.CANCELLED
        imported_count, imported_date = imported.get(item_id, (0, None))
        completed = max(len(finished), imported_count)
        active = active or (item_id in partial and not completed and not cancelled)
        latest_attempt = next((attempt for attempt in attempts if attempt.result == result.ACTIVE), None)
        status, second = viewing_statuses(
            active=active, latest=latest_attempt or (attempts[0] if attempts else None),
            completed=completed, plan=plans.get(item_id), decision=decisions.get(item_id),
            imported_date=imported_date,
        )
        latest = next((attempt.ended_at for attempt in finished if attempt.ended_at), None)
        latest = max(filter(None, (latest, imported_date)), default=None)
        summaries[item_id] = {
            **status_fields(status, second),
            "completed": completed,
            "last_watched": timezone.localtime(latest, ZoneInfo("Europe/Kyiv")).date() if latest else None,
        }
    return summaries


def jellyfin_link_exists():
    return Exists(JellyfinCard.objects.filter(item_id=OuterRef("pk")))


def filter_jellyfin(queryset, params):
    selection = params.get("jellyfin")
    if selection == "yes":
        return queryset.filter(jellyfin_link_exists())
    if selection == "no":
        return queryset.filter(~jellyfin_link_exists())
    return queryset


def catalog_season_name(season, cards, language, label):
    generic_names = {label.casefold(), f"season {season.number}"}
    for card in cards:
        titles = {entry.language: entry.title.strip() for entry in card.translations.all()}
        name = titles.get(language) or titles.get("en")
        if name and name.casefold() not in generic_names:
            return name
    return ""


def visible_seasons(seasons, settings):
    if not settings.hide_untitled_season_zero:
        return seasons
    titles = SeasonProviderTranslation.objects.filter(
        card__season_id=OuterRef("pk"), title__regex=r"\S",
    )
    return seasons.filter(~Q(number=0) | Exists(titles))


def seasons_catalog(request, company_filter, person_filter, *, include_viewing, item_ids=None, settings=None):
    settings = settings or SiteSettings.get_solo()
    language = (settings.default_metadata_language or request.LANGUAGE_CODE).split("-", 1)[0]
    priority = {provider: index for index, provider in enumerate(settings.tv_provider_priority)}
    ratings = UserRating.objects.filter(user=request.user, item_id=OuterRef("pk"))
    seasons = visible_seasons(Season.objects.all(), settings)
    if item_ids is not None:
        seasons = seasons.filter(pk__in=item_ids)
    seasons = company_filter.apply(person_filter.apply(seasons), media_field="show_id")
    seasons = filter_jellyfin(seasons, request.GET)
    if request.GET.get("season_zero") == "hide":
        seasons = seasons.exclude(number=0)
    seasons = seasons.select_related("show__item__trakt_card", "item").annotate(
        has_jellyfin=jellyfin_link_exists(),
        personal_rating=Subquery(ratings.values("value")[:1]),
    ).order_by("pk").prefetch_related("provider_cards__translations", "show__provider_cards__translations")
    season_ids = [season.pk for season in seasons]
    averages = season_imdb_averages(season_ids, settings.tv_provider_priority)
    tmdb_ratings = season_tmdb_ratings(season_ids)
    maximum, rating_places = rating_limits(settings.rating_scale)
    rows = []
    for season in seasons:
        cards = sorted(season.provider_cards.all(), key=lambda card: (
            priority.get(card.provider, len(priority)), card.provider,
        ))
        premiere, poster = None, ""
        for card in cards:
            premiere = premiere or card.air_date
            if card.provider == MetadataProvider.TMDB:
                translations = {entry.language: entry.poster_path for entry in card.translations.all()}
                path = next((translations[code] for code in (language, "en")
                             if translations.get(code, "").startswith("/")), "")
                if path:
                    poster = poster or f"https://image.tmdb.org/t/p/w342{quote(path)}"
            elif card.provider == MetadataProvider.TVDB:
                poster = poster or artwork_url(card.poster_url)
        providers = [{
            "code": card.provider,
            "label": card.get_provider_display(),
            "rating": tmdb_ratings.get(season.pk) if card.provider == MetadataProvider.TMDB else None,
        } for card in cards]
        if season.pk in averages:
            providers.append({"code": "imdb", "label": "IMDb", "rating": averages[season.pk]})
        label = str(season)
        name = catalog_season_name(season, cards, language, label)
        title = f"{season.show} · S{season.number:02d}"
        if name:
            title = f"{title} — «{name}»"
        rows.append({
            "title": title,
            "detail_url": reverse("client_season_detail", args=[season.pk]),
            "title_aliases": tuple(title_aliases((*cards, *season.show.provider_cards.all()))),
            "release_date": premiere,
            "added_at": season.item.added_at,
            "year": premiere.year if premiere else None,
            "has_jellyfin": season.has_jellyfin,
            "poster": poster,
            "providers": providers,
            "imdb_rating": averages.get(season.pk),
            "tmdb_rating": tmdb_ratings.get(season.pk),
            "personal_rating": display_rating(season.personal_rating, settings.rating_scale),
            "rating_maximum": maximum,
            "rating_step": "0.1" if rating_places else "1",
            "viewing": viewing_state(request.user, season) if include_viewing else None,
            "item_id": season.pk,
        })
    return rows


def episodes_catalog(request, company_filter, person_filter, *, include_viewing, item_ids=None, settings=None):
    settings = settings or SiteSettings.get_solo()
    language = settings.default_metadata_language or request.LANGUAGE_CODE
    priority = {provider: index for index, provider in enumerate(settings.tv_provider_priority)}
    ratings = UserRating.objects.filter(user=request.user, item_id=OuterRef("pk"))
    episodes = Episode.objects.all()
    if item_ids is not None:
        episodes = episodes.filter(pk__in=item_ids)
    episodes = company_filter.apply(person_filter.apply(episodes), media_field="season__show_id")
    episodes = filter_jellyfin(episodes, request.GET)
    episodes = list(episodes.select_related("season__show__item__trakt_card", "item__imdb_card", "item__trakt_card").annotate(
        has_jellyfin=jellyfin_link_exists(),
        personal_rating=Subquery(ratings.values("value")[:1]),
    ).order_by("pk").prefetch_related("provider_cards__translations", "season__show__provider_cards__translations"))
    summaries = individual_viewing_summaries(request.user, [episode.pk for episode in episodes]) if include_viewing else {}
    maximum, rating_places = rating_limits(settings.rating_scale)
    today = timezone.localdate(timezone=ZoneInfo("Europe/Kyiv"))
    rows = []
    for episode in episodes:
        cards = sorted(episode.provider_cards.all(), key=lambda card: (
            priority.get(card.provider, len(priority)), card.provider,
        ))
        premiere = next((card.air_date for card in cards if card.air_date), None)
        released = premiere is None or premiere <= today
        still = next((card.still_path for card in cards
                      if card.provider == MetadataProvider.TMDB and card.still_path.startswith("/")), "")
        title = next((
            entry.title for code in (language, "en") for card in cards
            for entry in card.translations.all() if entry.language == code and entry.title
        ), "")
        trakt = getattr(episode.item, "trakt_card", None)
        title = title or (trakt.title if trakt else "")
        heading = f"{episode.season.show} · {episode.season} · {episode}"
        rows.append({
            "detail_url": reverse("client_episode_detail", args=[episode.pk]),
            "title": f"{heading} · {title}" if title else heading,
            "imdb_ids": imdb_ids_for(episode.item, cards),
            "tmdb_rating": None,
            "title_aliases": tuple(title_aliases((*cards, *episode.season.show.provider_cards.all()))),
            "release_date": premiere,
            "added_at": episode.item.added_at,
            "year": premiere.year if premiere else None,
            "has_jellyfin": episode.has_jellyfin,
            "poster": f"https://image.tmdb.org/t/p/w342{quote(still)}" if still else next(
                (url for card in cards if card.provider == MetadataProvider.TVDB
                 and (url := artwork_url(card.still_path))), "",
            ),
            "providers": [{"code": card.provider, "label": card.get_provider_display(), "rating": None} for card in cards],
            "personal_rating": display_rating(episode.personal_rating, settings.rating_scale) if released else None,
            "rating_maximum": maximum if released else None,
            "rating_step": "0.1" if rating_places else "1",
            "viewing": summaries.get(episode.pk),
            "item_id": episode.pk,
        })
    return rows


def catalog_letter(value):
    return next((character.upper() for character in value if character.isalnum()), "#")


def local_media_titles(model, item_ids, language):
    items = model.objects.filter(pk__in=set(item_ids)).select_related(
        "item__imdb_card", "item__trakt_card",
    ).prefetch_related("provider_cards__translations", "item__jellyfin_cards")
    return {item.pk: media_title(item, language=language, fallback="") for item in items}


def media_group_navigation(groups):
    links = {}
    for group in groups:
        letter = catalog_letter(group["name"])
        links.setdefault(letter, {"text": letter, "label": letter, "url": f"#collection-{group['id']}"})
    return list(links.values())


def add_catalog_letters(rows, field):
    previous_letter = None
    for row in rows:
        letter = catalog_letter(row[field])
        if letter != previous_letter:
            row["catalog_letter"] = letter
        previous_letter = letter


def catalog_group_navigation(request, page, field):
    def group_value(row):
        return catalog_letter(row["title"]) if field == "title" else row["year"]

    first_positions = {}
    for index, row in enumerate(page.paginator.object_list):
        first_positions.setdefault(group_value(row), index)

    links = []
    for value, index in first_positions.items():
        row = page.paginator.object_list[index]
        group = str(value) if value is not None else ""
        anchor = f"catalog-{field}-" + ("-".join(f"{ord(character):x}" for character in group) or "unknown")
        page_number = index // page.paginator.per_page + 1
        if page_number == page.number:
            row["catalog_group_id"] = anchor
            url = f"#{anchor}"
        else:
            query = request.GET.copy()
            query["catalog_page"] = page_number
            url = f"?{query.urlencode()}#{anchor}"
        links.append({"text": group or "—", "label": group or _("Без года"), "url": url})

    previous = object()
    for row in page.object_list:
        value = group_value(row)
        if value != previous:
            row["catalog_group"] = str(value) if value is not None else _("Без года")
        previous = value
    return links


def catalog_page_links(request, page, parameter, *, anchor=""):
    links = {}
    for name, has_page, number in (
        ("catalog_next", page.has_next, page.next_page_number),
        ("catalog_previous", page.has_previous, page.previous_page_number),
    ):
        if has_page():
            query = request.GET.copy()
            query[parameter] = number()
            links[name] = f"?{query.urlencode()}{anchor}"
    return links


CATALOGS = {
    "client_series": series_catalog,
    "client_seasons": seasons_catalog,
    "client_movies": movies_catalog,
    "client_episodes": episodes_catalog,
}


def catalog_context(
    request, section, settings, catalog_page, load_rows, *, extra_credits=(), anchor="",
    include_release_date=False, default_sort=None, mixed_media=False, remember_sort=False, filmography=False,
):
    is_saved_catalog = section in {"client_watchlist", "client_favorites", "client_list_detail"}
    mixed_media = mixed_media or is_saved_catalog
    is_seasons = section == "client_seasons"
    include_release_date = include_release_date or section in {"client_movies", "client_series", "client_seasons"}
    hide_season_zero = is_seasons and request.GET.get("season_zero") == "hide"
    context = {"catalog_anchor": anchor}
    company_filter = CompanyFilter(request.GET, is_movie=None if mixed_media else section == "client_movies")
    person_filter = PersonFilter(request.GET, section=None if mixed_media else section, extra_credits=extra_credits)
    selected = set() if is_saved_catalog else set(request.GET.getlist("status")) & set(ViewingStatus.values)
    sort = request.GET.get("sort", "")
    if remember_sort:
        sort, sort_actions = sort_preference_view(request, section, filmography=filmography)
        context.update(sort_actions)
    sort_fields = {token.removeprefix("-") for token in sort.split(",")}
    include_viewing = bool(mixed_media or selected or sort_fields & {"status", "last_watched", "viewings"})
    rows = load_rows(company_filter, person_filter, include_viewing=include_viewing)
    is_episodes = section == "client_episodes"
    include_tmdb = not (is_seasons or is_episodes)
    context.update(is_seasons=is_seasons, is_movies=section == "client_movies",
                   is_episodes=is_episodes, include_tmdb=include_tmdb, include_release_date=include_release_date, show_catalog=True)
    context["show_catalog_added_date"] = remember_sort
    visible_statuses = selected
    if section == "client_watchlist":
        visible_statuses = {ViewingStatus.PLAN_WATCH, ViewingStatus.PLAN_REWATCH}
    if visible_statuses:
        rows = [
            row for row in rows
            if visible_statuses.intersection(
                (row["viewing"] or {}).get(field) for field in ("status_code", "rewatch_status_code")
            )
        ]
    context.update(status_choices=ViewingStatus.choices, selected_statuses=selected)
    maximum, _places = rating_limits(settings.rating_scale)
    rating_filter = SeriesRatingFilter(request.GET, maximum=maximum, include_tmdb=include_tmdb)
    has_rating_filter = any(request.GET.get(name) for name in rating_filter.fields)
    valid_rating_filter = rating_filter.is_valid()
    title_filter = TitleYearFilter(request.GET)
    has_title_filter = any(request.GET.get(name) for name in title_filter.fields)
    valid_title_filter = has_title_filter and title_filter.is_valid()
    if valid_title_filter:
        rows = title_filter.apply(rows)
    view = request.GET.get("view")
    filter_tab = request.GET.get("filter")
    jellyfin = request.GET.get("jellyfin")
    filter_tabs = {"title", "status", "jellyfin", "rating", "company", "people", "roles", "sorting", "closed"}
    if section == "client_watchlist":
        filter_tabs.add("priority")
    default_tab = "title" if is_saved_catalog else "status"
    if is_saved_catalog:
        filter_tabs.remove("status")
    selected_country = None
    if section in {"client_movies", "client_series"}:
        filter_tabs.add("country")
        selected_country = normalize_country(request.GET.get("country"))
        countries = {country for row in rows for country in row.get("countries", ())}
        if selected_country:
            countries.add(selected_country)
            rows = [row for row in rows if selected_country in row.get("countries", ())]
        names = country_names(countries, request.LANGUAGE_CODE)
        context.update(
            show_country_filter=True,
            selected_country=selected_country,
            country_choices=sorted(names.items(), key=lambda item: item[1].casefold()),
            preserved_country_query=[
                (key, values) for key, values in request.GET.lists() if key not in {"filter", "country", "catalog_page"}
            ],
        )
    if section == "client_series":
        filter_tabs.add("production")
        production_filter = ProductionStatusFilter(request.GET)
        rows = production_filter.apply(rows)
        context.update(
            production_filter=production_filter,
            preserved_production_query=[
                (key, values) for key, values in request.GET.lists()
                if key not in {"filter", "production_provider", "production_status"}
            ],
        )
    context.update(
        filter_tab=filter_tab if filter_tab in filter_tabs else default_tab,
        is_saved_catalog=is_saved_catalog,
        rating_filter=rating_filter,
        has_rating_filter=has_rating_filter,
        hide_season_zero=hide_season_zero,
        jellyfin_filter=jellyfin if jellyfin in {"yes", "no"} else None,
        filters_active=bool(
            hide_season_zero or selected or company_filter.selection or person_filter.selection or person_filter.role
            or jellyfin in {"yes", "no"} or selected_country
            or valid_title_filter or (has_rating_filter and valid_rating_filter)
            or (section == "client_series" and production_filter.provider)
        ),
        title_filter=title_filter,
        has_title_filter=has_title_filter,
        preserved_title_query=[
            (key, values) for key, values in request.GET.lists()
            if key != "filter" and key not in title_filter.fields
        ],
        person_filter=person_filter,
        preserved_person_query=[
            (key, values) for key, values in request.GET.lists() if key not in {"filter", "person", "person_role"}
        ],
        company_filter=company_filter,
        company_roles=company_filter.companies.get(company_filter.selection, {}).get("roles", ()),
        preserved_company_query=[
            (key, values) for key, values in request.GET.lists()
            if key not in {"filter", "company", "company_role"}
        ],
        preserved_rating_query=[
            (key, values) for key, values in request.GET.lists() if key not in rating_filter.fields
        ],
    )
    context["series_view"] = view if view in {"list", "table"} else "grid"
    if not is_seasons:
        add_imdb_ratings(rows)
    if valid_rating_filter:
        rows = rating_filter.apply(rows)
    if include_tmdb:
        add_metacritic_ratings(rows)
    rows, headers, rules, choices = table_sorting(
        rows, sort, include_tmdb=include_tmdb, is_seasons=is_seasons, include_added_at=is_saved_catalog or remember_sort,
        include_plan_priority=section == "client_watchlist", include_release_date=include_release_date,
        default_sort=default_sort or ("title" if remember_sort else None),
    )
    context.update(sort_headers=headers, sort_rules=rules, sort_choices=choices)
    page = Paginator(rows, 36).get_page(catalog_page)
    page_rows = page.object_list
    item_ids = [row["item_id"] for row in page_rows if row["item_id"] is not None]
    favorite_ids = set(MediaListEntry.objects.filter(
        media_list__user=request.user, media_list__key="favorites", item_id__in=item_ids,
    ).values_list("item_id", flat=True))
    for row in page_rows:
        row["is_favorite"] = row["item_id"] in favorite_ids
    if page_rows and not include_viewing:
        if is_seasons:
            summaries = {
                season.pk: viewing_state(request.user, season)
                for season in Season.objects.filter(pk__in=item_ids).select_related("show", "item")
            }
        elif section == "client_series":
            summaries = series_viewing_summaries(request.user, {
                show.pk: list(show.provider_cards.all())
                for show in TVShow.objects.filter(pk__in=item_ids).prefetch_related("provider_cards")
            }, settings.tv_provider_priority)
        else:
            summaries = individual_viewing_summaries(request.user, item_ids)
        for row in page_rows:
            row["viewing"] = summaries.get(row["item_id"])
    primary_sort = next(header["field"] for header in headers if header["priority"] == 1)
    if remember_sort and primary_sort in {"title", "year"}:
        context["catalog_group_links"] = catalog_group_navigation(request, page, primary_sort)
        context["catalog_group_by_year"] = primary_sort == "year"
    elif primary_sort == "title":
        add_catalog_letters(page_rows, "title")
    add_catalog_progress(request.user, page_rows, settings)
    context["series_list"] = page_rows
    context.update(catalog_page_links(request, page, "catalog_page", anchor=anchor))
    return context


@login_required(login_url="client_login")
def home(request):
    section = request.resolver_match.url_name
    if section in CATALOGS and request.method == "POST" and request.POST.get("action") in SORT_ACTIONS:
        return save_catalog_sort(request, section)
    context = {
        "section": section,
        "section_title": SECTIONS.get(section),
    }
    if section == "client_settings":
        context["page_refresh_pending"] = page_refresh_pending(request)
        context["show_public_comments"] = show_public_comments(request.user)
        context["recent_episode_date_choices"] = RecentEpisodeDate.choices
        context["recent_episode_preference"] = RecentEpisodePreference.objects.filter(user=request.user).first()
        context["recent_season_interval_max"] = RECENT_SEASON_INTERVAL_MAX
    if section == "client_settings" and request.method == "POST":
        if request.POST.get("action") == "save_recent_episode_date":
            choice = request.POST.get("recent_episode_date")
            collapse_choices = {"": None, "1": True, "0": False, "add": True}
            collapse = request.POST.get("collapse_season_episodes", "")
            hide_watched = request.POST.get("hide_watched_episodes", "1") == "1"
            hide_watched_movies = request.POST.get("hide_watched_movies", "1") == "1"
            hide_watched_seasons = request.POST.get("hide_watched_seasons", "1") == "1"
            interval_field = forms.IntegerField(required=False, min_value=1, max_value=RECENT_SEASON_INTERVAL_MAX)
            try:
                interval = interval_field.clean(request.POST.get("season_interval_minutes"))
            except ValidationError as error:
                messages.error(request, error.messages[0])
                return redirect(f"{reverse('client_settings')}#recent-episode-preferences")
            if choice not in {"", *RecentEpisodeDate.values} or collapse not in collapse_choices:
                messages.error(request, _("Выберите источник даты добавления."))
            elif (
                choice == "" and collapse == "" and interval is None
                and hide_watched and hide_watched_movies and hide_watched_seasons
            ):
                RecentEpisodePreference.objects.filter(user=request.user).delete()
            else:
                RecentEpisodePreference.objects.update_or_create(user=request.user, defaults={
                    "date_source": choice, "collapse_season_episodes": collapse_choices[collapse],
                    "add_collapsed_seasons": collapse == "add",
                    "season_interval_minutes": interval,
                    "hide_watched_episodes": hide_watched,
                    "hide_watched_movies": hide_watched_movies,
                    "hide_watched_seasons": hide_watched_seasons,
                })
            return redirect(f"{reverse('client_settings')}#recent-episode-preferences")
        if request.POST.get("action") == "save_comment_preferences":
            CommentPreference.objects.update_or_create(
                user=request.user,
                defaults={"show_public_comments": request.POST.get("show_public_comments") == "1"},
            )
            return redirect(f"{reverse('client_settings')}#comment-preferences")
        if context["page_refresh_pending"]:
            return redirect("client_settings")
        targets = {}
        upload = request.FILES.get("trakt_file")
        try:
            if not upload:
                raise TraktImportError(_("Выберите файл экспорта Trakt."))
            counts = import_export(request.user, read_export(upload), metadata_targets=targets)
        except TraktImportError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, _("Импорт Trakt завершён. Новые просмотры: %(history)s. Оценки: %(ratings)s. Планы: %(watchlist)s. Избранное: %(favorites)s. Списки: %(lists)s, записей в них: %(entries)s. Пропущено: %(skipped)s.") % {
                key: counts[key] for key in ("history", "ratings", "watchlist", "favorites", "lists", "entries", "skipped")
            })
            jobs = metadata_jobs(targets)
            if jobs:
                language = (SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE).lower().split("-")[0]
                try:
                    result = queue_trakt_metadata.delay(jobs, language if language in {"ru", "uk", "en"} else "en")
                except (OperationalError, RedisError):
                    messages.error(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
                else:
                    track_import(request, result, "Trakt", _("Метаданные из Trakt"),
                                 bulk=True, staged=True, refresh_path=request.path)
        return redirect("client_settings")
    is_fragment = section in CATALOGS and request.headers.get("X-Catalog-Fragment") == "1"
    catalog_page = request.GET.get("catalog_page")
    if section in CATALOGS and "catalog_page" in request.GET:
        request.GET = request.GET.copy()
        request.GET.pop("catalog_page")
    if not is_fragment and section in {"client_series", "client_movies"}:
        settings = SiteSettings.get_solo()
        if request.method == "POST" and request.POST.get("provider_result") == "1":
            return add_search_result(request, settings, is_movie=section == "client_movies")
        context.update(
            show_provider_search=True,
            **provider_search_context(request, settings, is_movie=section == "client_movies"),
        )
    if section in CATALOGS:
        settings = SiteSettings.get_solo()
        context.update(catalog_context(
            request, section, settings, catalog_page,
            lambda company, person, **options: CATALOGS[section](request, company, person, settings=settings, **options),
            remember_sort=True,
        ))
        if is_fragment:
            return render(request, "client/catalog_results.html", context)
    elif section in DIRECTORIES:
        if section == "client_people" and request.headers.get("X-Catalog-Fragment") != "1":
            if request.method == "POST" and request.POST.get("provider_result") == "1":
                return add_person_search_result(request, SiteSettings.get_solo())
            context.update(show_provider_search=True, **provider_search_context(
                request, SiteSettings.get_solo(), is_person=True,
            ))
        merge_action = directory_merge_action(request, section)
        if request.method == "POST":
            return merge_directory_rows(request, merge_action)
        context.update(
            show_directory=True,
            directory_merge_label=merge_action[2] if merge_action else "",
            **directory_context(request, section),
        )
        if section in {"client_people", "client_roles"}:
            add_catalog_letters(context["directory_rows"], "name")
            context.update(directory_scroll=True, **catalog_page_links(request, context["directory_page"], "page"))
            template = (
                "client/directory_results.html" if request.headers.get("X-Catalog-Fragment") == "1" else "client/home.html"
            )
            response = render(request, template, context)
            patch_vary_headers(response, ("X-Catalog-Fragment",))
            return response
    return render(request, "client/home.html", context)
