import json
import logging
from collections import defaultdict
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from . import tmdb, tvdb
from .imdb_ids import normalize_imdb_id
from .models import (
    Episode, EpisodeProviderMetadata, MetadataProvider, MovieProviderMetadata,
    SeasonProviderMetadata, TVShowProviderMetadata,
)
from .viewing import episode_air_date


logger = logging.getLogger(__name__)
CALENDAR_ZONE = ZoneInfo("Europe/Kyiv")


def calendar_update_targets(now, credentials):
    today = timezone.localdate(now, CALENDAR_ZONE)
    stale = Q(calendar_checked_at__isnull=True) | Q(calendar_checked_at__lt=now - timedelta(days=7))
    movie_due = stale & (Q(release_date__isnull=True) | Q(release_date__gte=today - timedelta(days=7)))
    show_due = stale & ~Q(status__in=[
        TVShowProviderMetadata.Status.ENDED, TVShowProviderMetadata.Status.CANCELED,
    ])
    for provider, key in [
        (MetadataProvider.TMDB, "TMDB_READ_ACCESS_TOKEN"),
        (MetadataProvider.TVDB, "TVDB_API_KEY"),
    ]:
        if not credentials[key]:
            continue
        for model, kind, due in [
            (MovieProviderMetadata, "movie", movie_due),
            (TVShowProviderMetadata, "tv", show_due),
        ]:
            cards = model.objects.filter(provider=provider)
            if not cards.exists():
                continue
            local_ids = set(cards.values_list("external_id", flat=True))
            try:
                if provider == MetadataProvider.TMDB:
                    changes = tmdb.iter_changed_ids(kind, today - timedelta(days=2), today)
                else:
                    changes = tvdb_changed_ids(kind, int((now - timedelta(days=2)).timestamp()))
                changed = local_ids.intersection(changes)
            except (tmdb.TMDBSearchError, tvdb.TVDBError):
                logger.exception("Calendar change feed failed for %s/%s", provider, kind)
                yield kind, None
                changed = set()
            yield from (
                (kind, pk) for pk in cards.filter(due | Q(external_id__in=changed)).values_list("pk", flat=True)
            )


def tvdb_changed_ids(kind, since):
    if kind == "movie":
        for row in tvdb.iter_calendar_updates("movies", since):
            if isinstance(row, dict) and row.get("methodInt") != 3 and row.get("recordId"):
                yield str(row["recordId"])
        return
    for row in tvdb.iter_calendar_updates("series", since):
        if isinstance(row, dict) and row.get("methodInt") != 3 and row.get("recordId"):
            yield str(row["recordId"])
    # Новый эпизод может прийти отдельно от изменения карточки сериала.
    # A new episode can arrive independently of an update to the series record.
    for row in tvdb.iter_calendar_updates("episodes", since):
        if isinstance(row, dict) and row.get("seriesId"):
            yield str(row["seriesId"])


def tvmaze_json(path):
    request = Request(f"https://api.tvmaze.com/{path}", headers={"User-Agent": "KinoVuzol"})
    try:
        with urlopen(request, timeout=5) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def tvmaze_show_id(cards):
    lookups = dict.fromkeys([
        ("thetvdb", card.external_id) for card in cards if card.provider == MetadataProvider.TVDB
    ] + [
        ("imdb", imdb_id) for card in cards if (imdb_id := normalize_imdb_id(card.imdb_id))
    ])
    for key, value in lookups:
        result = tvmaze_json(f"lookup/shows?{urlencode({key: value})}")
        if isinstance(result, dict) and type(result.get("id")) is int:
            return result["id"]
    return None


def tvmaze_airtimes(rows):
    matches = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            day = parse_date(row.get("airdate") or "")
            moment = parse_datetime(row.get("airstamp") or "")
        except (TypeError, ValueError):
            continue
        if day and moment and timezone.is_aware(moment):
            matches[(row.get("season"), row.get("number"), day)].append(moment)
    return {key: times[0] for key, times in matches.items() if len(times) == 1}


def series_release_dates(card):
    return (
        TVShowProviderMetadata.objects.filter(pk=card.pk).values_list("first_air_date", flat=True).first(),
        dict(SeasonProviderMetadata.objects.filter(
            season__show_id=card.show_id, provider=card.provider, air_date__isnull=False,
        ).values_list("season_id", "air_date")),
        dict(EpisodeProviderMetadata.objects.filter(
            episode__season__show_id=card.show_id, provider=card.provider, air_date__isnull=False,
        ).values_list("episode_id", "air_date")),
    )


def calendar_tvmaze_targets(now):
    earliest = timezone.localdate(now, CALENDAR_ZONE) - timedelta(days=1)
    return (
        EpisodeProviderMetadata.objects.filter(air_date__gte=earliest)
        .order_by().values_list("episode__season__show_id", flat=True).distinct().iterator()
    )


def refresh_calendar_airtimes(show, priority):
    episodes = list(Episode.objects.filter(season__show=show).select_related("season").prefetch_related("provider_cards"))
    rank = {provider: index for index, provider in enumerate(priority)}
    today = timezone.localdate(timezone=CALENDAR_ZONE)
    upcoming = [
        (episode, day) for episode in episodes
        if (day := episode_air_date(episode, rank)) and day >= today - timedelta(days=1)
    ]
    if not upcoming:
        return 0, False
    try:
        show_id = tvmaze_show_id(show.provider_cards.all())
        rows = tvmaze_json(f"shows/{show_id}/episodes?specials=1") if show_id is not None else None
        if rows is not None and not isinstance(rows, list):
            raise ValueError("Invalid TVmaze episode list")
    except (URLError, TimeoutError, ValueError):
        logger.exception("TVmaze schedule lookup failed for series %s", show.pk)
        return 1, False

    times = tvmaze_airtimes(rows or [])
    changed = []
    for episode, day in upcoming:
        moment = times.get((episode.season.number, episode.number, day))
        confirmed_day = day if moment else None
        if (episode.calendar_air_at, episode.calendar_air_date) != (moment, confirmed_day):
            episode.calendar_air_at, episode.calendar_air_date = moment, confirmed_day
            changed.append(episode)
    Episode.objects.bulk_update(changed, ["calendar_air_at", "calendar_air_date"], batch_size=200)
    return 0, bool(changed)
