from collections import defaultdict
from datetime import timedelta
from itertools import islice
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.db.models import F, OuterRef, Q, Subquery
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe

from catalog.models import (
    Episode, JellyfinCard, MediaItem, MediaKind, Movie, RecentEpisodeDate, RecentEpisodePreference, Season,
    RECENT_SEASON_INTERVAL_DEFAULT,
    SiteSettings, TVShow, ViewingAttempt, ViewingStatus,
)
from catalog.tvdb import artwork_url
from catalog.viewing import released_episodes, status_fields, viewing_state
from integrations.models import jellyfin_item_url

from .catalog_progress import catalog_progress, user_progress
from .movie_detail import episode_still, prioritized_cards, translated_values
from .now_playing import landscape_artwork


RAIL_LIMIT = 15
MODELS = {
    MediaKind.MOVIE: Movie,
    MediaKind.TV_SHOW: TVShow,
    MediaKind.SEASON: Season,
    MediaKind.EPISODE: Episode,
}
ROUTES = {
    MediaKind.MOVIE: "client_movie_detail",
    MediaKind.TV_SHOW: "client_series_detail",
    MediaKind.SEASON: "client_season_detail",
    MediaKind.EPISODE: "client_episode_detail",
}


def cancelled_episode_scope(user):
    cancelled_attempts = ViewingAttempt.objects.filter(user=user, result=ViewingAttempt.Result.CANCELLED)
    cancelled_ids = set(cancelled_attempts.filter(
        item__kind__in=(MediaKind.TV_SHOW, MediaKind.SEASON),
    ).values_list("item_id", flat=True))

    # Старая отменённая попытка может остаться в истории после возобновления просмотра.
    # A cancelled attempt can remain in history after viewing resumes.
    cancelled_containers = set()
    for model in (TVShow, Season):
        for media in model.objects.filter(pk__in=cancelled_ids).prefetch_related("provider_cards"):
            status, rewatch = viewing_state(user, media, summary=False, include_rewatch=True)
            if status == ViewingStatus.CANCELLED or rewatch == ViewingStatus.REWATCH_CANCELLED:
                cancelled_containers.add(media.pk)
    return Q(season_id__in=cancelled_containers) | Q(season__show_id__in=cancelled_containers)


def next_episode_ids(partial, completed, season_activity, priority, *, cancelled_scope):
    touched_ids = {
        *completed,
        *(pk for pk, (kind, *_rest) in partial.items() if kind == MediaKind.EPISODE),
    }
    touched = Episode.objects.filter(pk__in=touched_ids).values_list("pk", "season_id")
    blocked = set()
    for item_id, season_id in touched:
        if item_id in partial:
            blocked.add(season_id)
        if item_id in completed:
            season_activity[season_id] = max(
                filter(None, (season_activity.get(season_id), completed[item_id])), default=None,
            )
    ordered_seasons = sorted(
        set(season_activity) - blocked,
        key=lambda pk: (bool(season_activity[pk]), season_activity[pk], pk), reverse=True,
    )
    results = []
    for offset in range(0, len(ordered_seasons), RAIL_LIMIT):
        season_ids = ordered_seasons[offset:offset + RAIL_LIMIT]
        candidates = Episode.objects.filter(season_id__in=season_ids).exclude(cancelled_scope).exclude(
            pk__in=completed,
        ).order_by(
            "number", "pk",
        ).prefetch_related("provider_cards")
        first_by_season = {}
        for episode in released_episodes(candidates, priority):
            first_by_season.setdefault(episode.season_id, episode.pk)
        results.extend(first_by_season[pk] for pk in season_ids if pk in first_by_season)
        if len(results) >= RAIL_LIMIT:
            break
    return results[:RAIL_LIMIT]


def items_with_addition_date(items, date_source):
    date_field = {
        RecentEpisodeDate.JELLYFIN_LINK: "added_at",
        RecentEpisodeDate.JELLYFIN: "jellyfin_created_at",
    }.get(date_source)
    addition_date = F("added_at")
    if date_field:
        jellyfin_date = JellyfinCard.objects.filter(
            item_id=OuterRef("pk"), **{f"{date_field}__isnull": False},
        ).order_by(f"-{date_field}").values(date_field)[:1]
        addition_date = Subquery(jellyfin_date)
    return items.annotate(addition_date=addition_date).filter(addition_date__isnull=False)


def recent_ids_by_source(kind, date_source, *, exclude=()):
    items = MediaItem.objects.filter(kind=kind).exclude(pk__in=exclude)
    return list(items_with_addition_date(items, date_source).order_by(
        "-addition_date", "-pk",
    ).values_list("pk", flat=True)[:RAIL_LIMIT])


def recent_unwatched_season_ids(user, date_source):
    seasons = items_with_addition_date(MediaItem.objects.filter(kind=MediaKind.SEASON), date_source)
    ordered_ids = seasons.order_by("-addition_date", "-pk").values_list("pk", flat=True)
    return list(islice((
        pk for pk in ordered_ids.iterator(chunk_size=RAIL_LIMIT)
        if viewing_state(user, Season(pk=pk), summary=False) != ViewingStatus.COMPLETE
    ), RAIL_LIMIT))


def recently_added_episode_groups(season_ids, date_source, priority, *, interval_minutes=RECENT_SEASON_INTERVAL_DEFAULT):
    if not season_ids:
        return {}
    episodes = Episode.objects.filter(season_id__in=season_ids).prefetch_related("provider_cards")
    by_season = defaultdict(list)
    for episode in released_episodes(episodes, priority):
        by_season[episode.season_id].append(episode.pk)
    candidates = {season_id: ids for season_id, ids in by_season.items() if len(ids) > 1}
    if not candidates:
        return {}
    items = MediaItem.objects.filter(pk__in=[pk for ids in candidates.values() for pk in ids])
    dates = dict(items_with_addition_date(items, date_source).values_list("pk", "addition_date"))
    undated_links = set()
    if date_source == RecentEpisodeDate.JELLYFIN_LINK:
        # У старых привязок дата может отсутствовать. Сам эпизод при этом есть в Jellyfin.
        # Older links may have no timestamp even though the episode is linked to Jellyfin.
        missing_dates = {pk for ids in candidates.values() for pk in ids if pk not in dates}
        undated_links = set(JellyfinCard.objects.filter(item_id__in=missing_dates).values_list("item_id", flat=True))
    window = timedelta(minutes=interval_minutes)
    groups = {}
    for season_id, ids in candidates.items():
        # У карточек нет общего ID пакета. Используем интервал между первой и последней датами.
        # Cards have no shared batch ID. Use the time between the first and last timestamps.
        timestamps = [dates[pk] for pk in ids if pk in dates]
        if (
            len(timestamps) >= 2
            and all(pk in dates or pk in undated_links for pk in ids)
            and max(timestamps) - min(timestamps) <= window
        ):
            groups[season_id] = (max(timestamps), ids)
    return groups


def dashboard_items(kind, ids):
    model = MODELS[kind]
    queryset = model.objects.select_related("item__imdb_card", "item__trakt_card").prefetch_related(
        "provider_cards__translations", "item__jellyfin_cards",
    )
    if kind in {MediaKind.EPISODE, MediaKind.SEASON}:
        show = "season__show" if kind == MediaKind.EPISODE else "show"
        queryset = queryset.select_related(
            f"{show}__item__imdb_card", f"{show}__item__trakt_card",
        ).prefetch_related(f"{show}__provider_cards__translations", f"{show}__item__jellyfin_cards")
    return queryset.in_bulk(ids)


def card_poster(cards, language):
    for card in cards:
        path = translated_values(card, language, ("poster_path",))["poster_path"]
        if path and path.startswith("/"):
            return f"https://image.tmdb.org/t/p/w342{quote(path)}"
        if poster := artwork_url(card.poster_url):
            return poster
    return ""


def card_title(cards, language):
    return next((
        title for card in cards
        if (title := translated_values(card, language, ("title",))["title"] or getattr(card, "original_title", ""))
    ), "")


def dashboard_card(media, kind, settings, language, *, wide, watch_progress):
    priority = settings.movie_provider_priority if kind == MediaKind.MOVIE else settings.tv_provider_priority
    cards = prioritized_cards(media.provider_cards.all(), priority)
    artwork = ""
    subtitle = ""
    title = card_title(cards, language)
    year = None
    if kind == MediaKind.EPISODE:
        show = media.season.show
        show_cards = prioritized_cards(show.provider_cards.all(), priority)
        trakt = getattr(media.item, "trakt_card", None)
        episode_title = title or (trakt.title if trakt else "")
        title = card_title(show_cards, language) or str(show)
        number = f"S{media.season.number:02}E{media.number:02}"
        subtitle = f"{number} · {episode_title}" if episode_title else number
        artwork = next((url for card in cards if (url := episode_still(card, "w780"))), "")
        artwork = artwork or landscape_artwork(show_cards) or card_poster(show_cards, language)
    elif kind == MediaKind.SEASON:
        show_cards = prioritized_cards(media.show.provider_cards.all(), priority)
        subtitle = title or str(media)
        title = card_title(show_cards, language) or str(media.show)
        artwork = card_poster(cards, language) or card_poster(show_cards, language)
    else:
        field = "release_date" if kind == MediaKind.MOVIE else "first_air_date"
        premiere = next((value for card in cards if (value := getattr(card, field))), None)
        year = premiere.year if premiere else None
        title = title or str(media)
        artwork = (landscape_artwork(cards) if wide else "") or card_poster(cards, language)

    jellyfin_card = min(media.item.jellyfin_cards.all(), key=lambda card: card.pk, default=None)
    return {
        "title": title, "subtitle": subtitle, "year": year, "image": artwork, "watch_progress": watch_progress,
        "url": reverse(ROUTES[kind], args=[media.pk]),
        "jellyfin_card": jellyfin_card,
        "jellyfin_url": jellyfin_item_url(settings.jellyfin_base_url, jellyfin_card.pk if jellyfin_card else None),
    }


def resume_items(user, partial, show_watched, *, cancelled_scope):
    episode_ids = [pk for pk, (kind, *_rest) in partial.items() if kind == MediaKind.EPISODE]
    cancelled_episodes = set(Episode.objects.filter(cancelled_scope, pk__in=episode_ids).values_list("pk", flat=True))
    resumed = defaultdict(list)
    statuses = {}
    for item_id in sorted(partial, key=lambda pk: (bool(partial[pk][1]), partial[pk][1], pk), reverse=True):
        kind = partial[item_id][0]
        if item_id in cancelled_episodes or len(resumed[kind]) >= RAIL_LIMIT:
            continue
        media = MODELS[kind](pk=item_id)
        status, rewatch = viewing_state(user, media, summary=False, include_rewatch=True)
        if not show_watched and status == ViewingStatus.COMPLETE and rewatch != ViewingStatus.REWATCHING:
            continue
        resumed[kind].append(item_id)
        statuses[item_id] = status_fields(status, rewatch)
    return resumed, statuses


@login_required(login_url="client_login")
@require_safe
def dashboard(request):
    settings = SiteSettings.get_solo()
    language = (settings.default_metadata_language or request.LANGUAGE_CODE).lower().split("-", 1)[0]
    partial, completed, season_activity = user_progress(request.user)
    cancelled_scope = cancelled_episode_scope(request.user)
    resumed, resume_statuses = resume_items(
        request.user, partial, settings.show_watched_in_continue_watching, cancelled_scope=cancelled_scope,
    )
    next_ids = next_episode_ids(
        partial, completed, season_activity, settings.tv_provider_priority, cancelled_scope=cancelled_scope,
    )
    movies, shows, seasons, episodes = MediaKind.MOVIE, MediaKind.TV_SHOW, MediaKind.SEASON, MediaKind.EPISODE
    preference = RecentEpisodePreference.objects.filter(user=request.user).first()
    recent_date_source = (preference.date_source if preference else "") or settings.recent_episode_date
    collapse = preference.collapse_season_episodes if preference else None
    if collapse is None:
        collapse = settings.collapse_recent_season_episodes
    hide_watched_seasons = preference is None or preference.hide_watched_seasons
    recent_season_ids = (
        recent_unwatched_season_ids(request.user, recent_date_source)
        if hide_watched_seasons else recent_ids_by_source(seasons, recent_date_source)
    )
    interval = (preference.season_interval_minutes if preference else None) or settings.recent_season_interval_minutes
    hide_watched = preference is None or preference.hide_watched_episodes
    hidden_episode_ids = set(completed) if hide_watched else set()
    add_collapsed_seasons = collapse and preference and preference.add_collapsed_seasons
    if collapse:
        candidate_season_ids = set(recent_season_ids)
        if add_collapsed_seasons:
            recent_episode_ids = recent_ids_by_source(episodes, recent_date_source, exclude=hidden_episode_ids)
            candidate_season_ids.update(
                Episode.objects.filter(pk__in=recent_episode_ids).values_list("season_id", flat=True)
            )
        episode_groups = recently_added_episode_groups(
            candidate_season_ids, recent_date_source, settings.tv_provider_priority, interval_minutes=interval,
        )
        if add_collapsed_seasons:
            season_dates = dict(items_with_addition_date(
                MediaItem.objects.filter(pk__in=recent_season_ids), recent_date_source,
            ).values_list("pk", "addition_date"))
            for season_id, (added_at, _episode_ids) in episode_groups.items():
                if season_id in season_dates:
                    continue
                if hide_watched_seasons and viewing_state(
                    request.user, Season(pk=season_id), summary=False,
                ) == ViewingStatus.COMPLETE:
                    continue
                season_dates[season_id] = added_at
            recent_season_ids = sorted(
                season_dates, key=lambda pk: (season_dates[pk], pk), reverse=True,
            )[:RAIL_LIMIT]
        for season_id in recent_season_ids:
            if season_id in episode_groups:
                hidden_episode_ids.update(episode_groups[season_id][1])
    recent_episode_ids = recent_ids_by_source(episodes, recent_date_source, exclude=hidden_episode_ids)
    hide_watched_movies = preference is None or preference.hide_watched_movies
    recent_movie_ids = recent_ids_by_source(movies, recent_date_source, exclude=completed if hide_watched_movies else ())
    groups = [
        (_("Фильмы"), [
            ("resume-movies", _("Продолжить просмотр"), movies, resumed[movies], True),
            ("recent-movies", _("Недавно добавленные фильмы"), movies, recent_movie_ids, False),
        ]),
        (_("Сериалы"), [
            ("resume-episodes", _("Продолжить просмотр"), episodes, resumed[episodes], True),
            ("next-episode", _("Следующий эпизод"), episodes, next_ids, True),
            ("recent-episodes", _("Недавно добавленные эпизоды"), episodes, recent_episode_ids, True),
            ("recent-seasons", _("Недавно добавленные сезоны"), seasons, recent_season_ids, False),
            ("recent-series", _("Недавно добавленные сериалы"), shows, recent_ids_by_source(shows, recent_date_source), False),
        ]),
    ]
    ids_by_kind = defaultdict(set)
    for _title, rails in groups:
        for _key, _label, kind, ids, _wide in rails:
            ids_by_kind[kind].update(ids)
    items = {kind: dashboard_items(kind, ids) for kind, ids in ids_by_kind.items() if ids}
    progress = catalog_progress(
        request.user, set().union(*ids_by_kind.values()), settings, playback=(partial, completed),
    )
    rendered_groups = []
    for title, rails in groups:
        shelves = []
        for key, label, kind, ids, wide in rails:
            by_id = items.get(kind, {})
            statuses = resume_statuses if key in {"resume-movies", "resume-episodes"} else {}
            shelves.append({
                "key": key, "title": label, "wide": wide,
                "cards": [
                    {
                        **dashboard_card(
                            by_id[pk], kind, settings, language, wide=wide, watch_progress=progress.get(pk),
                        ),
                        "viewing": statuses.get(pk),
                    }
                    for pk in ids if pk in by_id
                ],
            })
        rendered_groups.append({"title": title, "shelves": shelves})
    return render(request, "client/home.html", {
        "section": "client_home", "section_title": _("Главная"), "dashboard_groups": rendered_groups,
        "recent_date_label": dict(RecentEpisodeDate.choices).get(recent_date_source),
        "recent_movie_hide_watched": hide_watched_movies,
        "recent_season_hide_watched": hide_watched_seasons,
        "recent_episode_hide_watched": hide_watched,
        "recent_episode_collapse_interval": interval if collapse else None,
    })
