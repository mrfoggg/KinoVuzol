from collections import defaultdict
from uuid import UUID

from django.db.models import Max, OuterRef, Q, Subquery
from django.utils import timezone

from catalog.models import (
    Episode, EpisodeProviderMetadata, JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection,
    MediaItem, MediaKind, MovieProviderMetadata, ViewingAttempt,
)
from catalog.viewing import JELLYFIN_PLAYBACK_TIMEOUT, progress, released_episodes


def user_progress(user, *, item_ids=None):
    playable = (MediaKind.MOVIE, MediaKind.EPISODE)
    partial = {}
    completed = {}
    season_activity = {}
    rewatching = set()
    attempts = ViewingAttempt.objects.filter(user=user, item__kind__in=(*playable, MediaKind.SEASON)).order_by()
    if item_ids is not None:
        attempts = attempts.filter(item_id__in=item_ids)
    for item_id, kind, active, finished, completed_id, active_rewatch in attempts.values("item_id", "item__kind").annotate(
        active=Max("started_at", filter=Q(result=ViewingAttempt.Result.ACTIVE)),
        finished=Max("ended_at", filter=Q(result=ViewingAttempt.Result.COMPLETE)),
        completed_id=Max("pk", filter=Q(result=ViewingAttempt.Result.COMPLETE)),
        active_rewatch=Max("pk", filter=Q(result=ViewingAttempt.Result.ACTIVE, is_rewatch=True)),
    ).values_list("item_id", "item__kind", "active", "finished", "completed_id", "active_rewatch"):
        if kind == MediaKind.SEASON:
            if active:
                season_activity[item_id] = active
            continue
        if active:
            partial[item_id] = (kind, active, 0, 0)
        if active_rewatch:
            rewatching.add(item_id)
        if completed_id:
            completed[item_id] = finished

    summaries = JellyfinViewingSummary.objects.filter(user=user, item__kind__in=playable).filter(
        Q(played=True) | Q(play_count__gt=0) | Q(position_ticks__gt=0)
    )
    if item_ids is not None:
        summaries = summaries.filter(item_id__in=item_ids)
    summaries = summaries.annotate(saved_duration=Subquery(
        JellyfinCard.objects.filter(pk=OuterRef("position_source_id")).values("runtime_ticks")[:1],
    ))
    # Сначала собираем завершения со всех профилей, затем сверяем с позицией воспроизведения.
    # Gather completions from every profile before checking saved playback positions.
    saved_positions = []
    for item_id, kind, played, count, activity, position, duration in summaries.values_list(
        "item_id", "item__kind", "played", "play_count", "last_played_at", "position_ticks",
        "saved_duration",
    ):
        if position and (not played or item_id in rewatching):
            saved_at = partial[item_id][1] if item_id in rewatching else activity
            saved_positions.append((item_id, kind, saved_at, position, duration or 0))
        if (played or count) and (played or not position):
            completed[item_id] = max(filter(None, (completed.get(item_id), activity)), default=None)
    for item_id, kind, activity, position, duration in saved_positions:
        if item_id in completed and (not activity or (completed[item_id] and activity <= completed[item_id])):
            continue
        old = partial.get(item_id)
        if not old or (bool(activity), activity, position) > (bool(old[1]), old[1], old[2]):
            partial[item_id] = (kind, activity, position, duration)

    live = {}
    connections = JellyfinWebhookConnection.objects.filter(
        user=user, playback_at__gte=timezone.now() - JELLYFIN_PLAYBACK_TIMEOUT,
    ).exclude(playback={}).order_by("playback_at", "pk")
    for playback, activity in connections.values_list("playback", "playback_at"):
        try:
            external_id = UUID(playback.get("item_id", ""))
        except (ValueError, TypeError, AttributeError):
            continue
        live[external_id] = (activity, playback.get("position") or 0, playback.get("duration") or 0)
    live_cards = JellyfinCard.objects.filter(pk__in=live, item__kind__in=playable)
    if item_ids is not None:
        live_cards = live_cards.filter(item_id__in=item_ids)
    for external_id, item_id, kind in live_cards.values_list("pk", "item_id", "item__kind"):
        activity, position, duration = live[external_id]
        old = partial.get(item_id)
        if not position and item_id in rewatching and old and old[2]:
            continue
        if not old or not old[1] or activity >= old[1]:
            partial[item_id] = (kind, activity, position, duration)
    return partial, completed, season_activity


def playback_durations(item_ids, partial, settings):
    durations = {}
    for kind, model, field, priority in (
        (MediaKind.MOVIE, MovieProviderMetadata, "movie_id", settings.movie_provider_priority),
        (MediaKind.EPISODE, EpisodeProviderMetadata, "episode_id", settings.tv_provider_priority),
    ):
        missing = [
            pk for pk in item_ids if pk in partial and partial[pk][0] == kind and partial[pk][2] and not partial[pk][3]
        ]
        rank = {provider: index for index, provider in enumerate(priority)}
        cards = model.objects.filter(**{f"{field}__in": missing}, runtime__gt=0).values_list(field, "provider", "runtime")
        for item_id, _provider, runtime in sorted(cards, key=lambda row: (rank.get(row[1], len(rank)), row[1])):
            durations.setdefault(item_id, runtime * 60 * 10_000_000)
    return durations


def catalog_progress(user, item_ids, settings, *, playback=None):
    if not item_ids:
        return {}
    kinds = dict(MediaItem.objects.filter(pk__in=item_ids).values_list("pk", "kind"))
    seasons = {pk for pk, kind in kinds.items() if kind == MediaKind.SEASON}
    shows = {pk for pk, kind in kinds.items() if kind == MediaKind.TV_SHOW}
    available = []
    if seasons or shows:
        episodes = Episode.objects.filter(Q(season_id__in=seasons) | Q(season__show_id__in=shows)).select_related(
            "season",
        ).prefetch_related("provider_cards")
        available = released_episodes(episodes, settings.tv_provider_priority)
    if playback is None:
        partial, completed, _season_activity = user_progress(user, item_ids={*kinds, *(episode.pk for episode in available)})
    else:
        partial, completed = playback
    durations = playback_durations(kinds, partial, settings)

    # Один эпизод учитывается один раз, даже если просмотр отмечен в KinoVuzol и Jellyfin.
    # Each episode is counted once even if it is marked watched in both KinoVuzol and Jellyfin.
    episode_counts = defaultdict(int)
    watched_counts = defaultdict(int)
    for episode in available:
        for item_id in (episode.season_id, episode.season.show_id):
            episode_counts[item_id] += 1
            watched_counts[item_id] += episode.pk in completed

    result = {}
    active_seasons = {
        attempt.item_id: attempt for attempt in ViewingAttempt.objects.filter(
            user=user, item_id__in=seasons, result=ViewingAttempt.Result.ACTIVE, is_rewatch=True,
        ) if attempt.required_items
    }
    for item_id, kind in kinds.items():
        if item_id in active_seasons:
            attempt = active_seasons[item_id]
            result[item_id] = {"value": progress(attempt), "max": len(attempt.required_items)}
        elif kind in {MediaKind.SEASON, MediaKind.TV_SHOW}:
            result[item_id] = {"value": watched_counts[item_id], "max": max(1, episode_counts[item_id])}
        else:
            _kind, _activity, position, duration = partial.get(item_id, (None, None, 0, 0))
            duration = duration or durations.get(item_id, 0)
            value = (
                min(100, max(1, position * 100 // duration))
                if position and duration else 100 * (item_id in completed and item_id not in partial)
            )
            result[item_id] = {"value": value, "max": 100}
    return result


def add_catalog_progress(user, rows, settings):
    progress = catalog_progress(user, {row["item_id"] for row in rows if row.get("item_id")}, settings)
    for row in rows:
        row["watch_progress"] = progress.get(row.get("item_id"))
