from collections import defaultdict
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.humanize.templatetags.humanize import ordinal
from django.db import transaction
from django.db.models import Exists, F, Max, Min, OuterRef, Q, Subquery, Value
from django.db.models.functions import Greatest
from django.utils import timezone
from django.utils.translation import get_language, gettext, gettext_lazy as _, pgettext

from .models import Episode, JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection, MediaItem, MediaKind, Season, SiteSettings, TVShow, ViewingAttempt, ViewingDecision, ViewingPlan, ViewingPriority, ViewingStatus

Result = ViewingAttempt.Result
JELLYFIN_PLAYBACK_TIMEOUT = timedelta(minutes=3)


class ViewingPlaybackActive(Exception):
    pass


class ViewingActionUnavailable(Exception):
    pass


def manual_viewing_restrictions(*, active, completed, plan):
    unavailable = {}
    if active:
        unavailable["plan_watch"] = unavailable["plan_rewatch"] = _("Есть активный просмотр")
        unavailable["set_unwatched"] = unavailable["plan_watch"]
    elif completed:
        unavailable["plan_watch"] = _("Уже просмотрено")
        unavailable["set_unwatched"] = unavailable["plan_watch"]
        if not plan:
            unavailable["set_watched"] = unavailable["plan_watch"]
    else:
        unavailable["plan_rewatch"] = _("Ещё не просмотрено")
    if not active:
        unavailable["cancel"] = _("Нет активного просмотра")
    if not plan:
        unavailable["clear_plan"] = _("Нет плана просмотра")
        unavailable.setdefault("set_unwatched", unavailable["clear_plan"])
    return unavailable


def live_playback_items(user, item_ids):
    external_ids = set()
    states = JellyfinWebhookConnection.objects.filter(
        user=user, playback_at__gte=timezone.now() - JELLYFIN_PLAYBACK_TIMEOUT,
    ).exclude(playback={}).values_list("playback__item_id", flat=True)
    for external_id in states:
        try:
            external_ids.add(UUID(external_id))
        except (ValueError, TypeError, AttributeError):
            continue
    return set(JellyfinCard.objects.filter(
        pk__in=external_ids, item_id__in=item_ids,
    ).values_list("item_id", flat=True))


def has_live_viewing_playback(user, media):
    if isinstance(media, (Season, TVShow)):
        return bool(live_playback_items(user, all_episodes(media).values("pk")))
    return bool(live_playback_items(user, [media.pk]))


def partial_playback_items(user, item_ids):
    return set(JellyfinViewingSummary.objects.filter(
        user=user, item_id__in=item_ids, played=False, position_ticks__gt=0,
    ).values_list("item_id", flat=True))


def all_episodes(media):
    return Episode.objects.filter(season=media) if isinstance(media, Season) else Episode.objects.filter(season__show=media)


def available_episodes(media):
    episodes = all_episodes(media)
    # При расхождении дат используем дату приоритетного источника. Эпизоды без даты
    # входят в прогресс как доступные, пока провайдер не сообщит дату премьеры.
    # When air dates disagree, use the preferred provider's date. Episodes without a date
    # count as available until a provider supplies one.
    priority = SiteSettings.get_solo().tv_provider_priority
    return released_episodes(episodes.select_related("season").prefetch_related("provider_cards"), priority)


def released_episodes(episodes, priority):
    rank = {provider: index for index, provider in enumerate(priority)}
    today = timezone.localdate(timezone=ZoneInfo("Europe/Kyiv"))
    return [episode for episode in episodes if (episode_air_date(episode, rank) or today) <= today]


def episode_air_date(episode, rank):
    return next((
        card.air_date for card in sorted(
            episode.provider_cards.all(),
            key=lambda card: (rank.get(card.provider, len(rank)), card.provider),
        ) if card.air_date is not None
    ), None)


PLAN_OPERATIONS = {
    "plan_watch": ViewingStatus.PLAN_WATCH,
    "plan_rewatch": ViewingStatus.PLAN_REWATCH,
}
DECISION_OPERATIONS = {
    "abandon": ViewingStatus.ABANDONED,
    "skip_rewatch": ViewingStatus.NO_REWATCH,
    "reset_rewatch": "",
}
MANUAL_VIEWING_OPERATIONS = {"resume", "cancel", "complete", "clear_plan", *PLAN_OPERATIONS, *DECISION_OPERATIONS}
CLIENT_VIEWING_OPERATIONS = {
    *MANUAL_VIEWING_OPERATIONS, "set_unwatched", "set_watched",
}
REWATCH_BASE_STATUSES = {ViewingStatus.COMPLETE, ViewingStatus.CAUGHT_UP}
CONTAINER_VIEWING_OPERATIONS = MANUAL_VIEWING_OPERATIONS


def parse_viewing_priority(value):
    return next((priority for priority in ViewingPriority if str(priority.value) == value), None)


def viewing_plans(user, item_ids):
    return {
        item_id: ViewingStatus(status)
        for item_id, status in ViewingPlan.objects.filter(user=user, item_id__in=item_ids).values_list("item_id", "status")
    }


def jellyfin_viewings(user, item_ids, *, include_source=False):
    rows = JellyfinViewingSummary.objects.filter(user=user, item_id__in=item_ids).values("item_id").annotate(
        count=Max("play_count"),
        played=Max("play_count", filter=Q(played=True)),
        last=Max("last_played_at"),
    )
    if include_source:
        # У разных профилей могут быть разные даты. Берём источник из записи с самой поздней датой.
        # Profiles may have different dates. Use the source from the row with the latest date.
        latest = JellyfinViewingSummary.objects.filter(
            user=user, item_id=OuterRef("item_id"), last_played_at__isnull=False,
        ).order_by("-last_played_at", "-pk")
        rows = rows.annotate(source=Subquery(latest.values("last_played_source")[:1]))
    return {
        row["item_id"]: (
            max(row["count"], int(row["played"] is not None)), row["last"],
            *((row["source"],) if include_source else ()),
        )
        for row in rows
    }


def episode_viewing_history(user, media):
    episodes = list(all_episodes(media).select_related("season").order_by("season__number", "number", "pk"))
    episode_ids = [episode.pk for episode in episodes]
    imported = jellyfin_viewings(user, episode_ids, include_source=True)
    attempts_by_episode = defaultdict(list)
    for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=episode_ids).order_by("-started_at", "-pk"):
        attempts_by_episode[attempt.item_id].append(attempt)

    history = []
    for episode in episodes:
        attempts = attempts_by_episode.get(episode.pk, [])
        jellyfin_history = imported.get(episode.pk)
        played_in_jellyfin = bool(jellyfin_history and jellyfin_history[0])
        if attempts or played_in_jellyfin:
            history.append({
                "episode": episode,
                "history": attempts,
                "jellyfin_history": jellyfin_history if played_in_jellyfin else None,
            })
    return history


def viewing_count_label(number):
    if number % 10 == 1 and number % 100 != 11:
        label = pgettext("viewing count ending in 1 except 11", "%(number)s раз")
    elif 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        label = gettext("%(number)s раза")
    else:
        label = gettext("%(number)s раз")
    return label % {"number": number}


def season_viewing_history(viewing, episode_history):
    sessions = {attempt.pk: {"attempt": attempt, "episodes": [], "progress": 0} for attempt in viewing["history"]}
    outside = []
    can_clear_outside = False
    jellyfin = []
    for entry in episode_history:
        episode = entry["episode"]
        if entry["jellyfin_history"]:
            jellyfin.append(entry)
        by_session = defaultdict(list)
        for attempt in entry["history"]:
            by_session[attempt.parent_id if attempt.parent_id in sessions else None].append(attempt)
        for session_id, history in by_session.items():
            completed = [attempt for attempt in history if attempt.result == Result.COMPLETE]
            row = {
                "episode": episode,
                "history": history,
                "last_completed": max((attempt.ended_at for attempt in completed if attempt.ended_at), default=None),
                "count_label": viewing_count_label(len(completed)) if len(completed) > 1 else "",
                "group_delete_attempt": completed[0] if len(completed) > 1 else None,
            }
            if session_id is None:
                outside.append(row)
                can_clear_outside |= bool(completed)
                continue
            session = sessions[session_id]
            session["episodes"].append(row)
            if str(episode.pk) in session["attempt"].required_items and any(
                attempt.result == Result.COMPLETE for attempt in history
            ):
                session["progress"] += 1
    return {
        "sessions": list(sessions.values()), "outside": outside, "can_clear_outside": can_clear_outside,
        "jellyfin": jellyfin,
        "first_viewing": {
            "first_viewing": True, "first_viewing_at": viewing["first_viewing_at"],
        } if viewing.get("first_viewing") else None,
    }


def episode_session_history(user, episode, viewing):
    history = list(viewing["history"])
    jellyfin = viewing["jellyfin_history"]
    season_attempt_ids = {attempt.parent_id for attempt in history if attempt.parent_id}
    series_attempt_ids = ViewingAttempt.objects.filter(
        user=user, item_id=episode.season_id, pk__in=season_attempt_ids,
    ).values("parent_id")
    show_attempts = ViewingAttempt.objects.filter(
        user=user, item_id=episode.season.show_id, pk__in=series_attempt_ids,
    ).order_by("-started_at", "-pk")
    return series_viewing_history(user, episode.season.show, {"history": show_attempts}, [{
        "episode": episode, "history": history, "jellyfin_history": jellyfin if jellyfin and jellyfin[0] else None,
    }], season_attempt_ids=season_attempt_ids)


def series_viewing_history(user, show, viewing, episode_history, *, season_attempt_ids=None):
    by_season = defaultdict(list)
    for entry in episode_history:
        by_season[entry["episode"].season_id].append(entry)
    attempts = defaultdict(list)
    season_attempts = ViewingAttempt.objects.filter(user=user, item__season__show=show).order_by("-started_at", "-pk")
    if season_attempt_ids is not None:
        season_attempts = season_attempts.filter(pk__in=season_attempt_ids)
    for attempt in season_attempts:
        attempts[attempt.item_id].append(attempt)
    sessions = {
        attempt.pk: {"attempt": attempt, "seasons": [], "completed_seasons": set()}
        for attempt in viewing["history"]
    }
    outside = []
    jellyfin = []
    for season in show.seasons.filter(pk__in=by_season.keys() | attempts.keys()).order_by("number", "pk"):
        history = season_viewing_history({"history": attempts[season.pk]}, by_season[season.pk])
        standalone = []
        for season_session in history["sessions"]:
            attempt = season_session["attempt"]
            series_session = sessions.get(attempt.parent_id)
            if series_session is None:
                standalone.append(season_session)
                continue
            series_session["seasons"].append({"season": season, "session": season_session})
            if attempt.result == Result.COMPLETE and str(season.pk) in series_session["attempt"].required_items:
                series_session["completed_seasons"].add(season.pk)
        if standalone or history["outside"]:
            outside.append({"season": season, "history": {
                "sessions": standalone, "outside": history["outside"], "can_clear_outside": history["can_clear_outside"],
            }})
        jellyfin.extend(history["jellyfin"])
    return {"show": show, "sessions": list(sessions.values()), "outside": outside, "jellyfin": jellyfin}


def inferred_first_viewing(completed, watched, available, total, terminal):
    # Полный набор эпизодов подтверждает первый просмотр, но не число повторов.
    return completed == 0 and terminal and 0 < watched == available == total


def season_episode_total(season):
    # Сверяем каталог с данными провайдеров, чтобы учесть ещё не импортированные серии.
    # Compare the catalog with provider data to account for episodes not yet imported.
    return max([
        season.episodes.count(),
        *(card.episode_count or 0 for card in season.provider_cards.all()),
    ])


def viewing_descendants(media):
    if isinstance(media, Season):
        return Q(item__episode__season=media)
    return Q(item__season__show=media) | Q(item__episode__season__show=media)


def cancel_only(status):
    return status in {ViewingStatus.ACTIVE, ViewingStatus.REWATCHING}


def viewing_state(user, media, *, summary=True, include_rewatch=False):
    attempts = ViewingAttempt.objects.filter(user=user, item_id=media.pk)
    active = attempts.filter(result=Result.ACTIVE).first()
    has_active = active is not None
    if not has_active and isinstance(media, (Season, TVShow)):
        has_active = ViewingAttempt.objects.filter(viewing_descendants(media), user=user, result=Result.ACTIVE).exists()
    completions = attempts.filter(result=Result.COMPLETE)
    completed = completions.count()
    latest = active or attempts.exclude(result=Result.ACTIVE).order_by("-ended_at", "-pk").first()
    cancelled = latest if not has_active and latest and latest.result == Result.CANCELLED else None
    imported = {}
    latest_episode_completion = None
    first_viewing_at = None
    total = 0
    manually_completed = False
    if isinstance(media, (Season, TVShow)):
        episodes = available_episodes(media)
        manually_completed = completions.filter(manually_completed=True).exists()
        episode_ids = {episode.pk for episode in episodes}
        imported = jellyfin_viewings(user, episode_ids)
        episode_completions = dict(ViewingAttempt.objects.filter(
            user=user, item_id__in=episode_ids, result=Result.COMPLETE,
        ).order_by().values("item_id").annotate(latest=Max("ended_at")).values_list("item_id", "latest"))
        watched = len(episode_completions.keys() | {pk for pk, (count, _) in imported.items() if count})
        latest_episode_completion = max(
            (date for date in (*episode_completions.values(), *(date for count, date in imported.values() if count)) if date),
            default=None,
        )
        if isinstance(media, Season):
            total = season_episode_total(media)
            terminal = 0 < total == len(episode_ids)
        else:
            show_status = next((card.status for card in media.provider_cards.all() if card.status), "")
            terminal = show_status in {"Ended", "Canceled"}
            total = all_episodes(media).count()
    else:
        episode_ids, watched, terminal = set(), 0, True

    is_container = isinstance(media, (Season, TVShow))
    live = has_live_viewing_playback(user, media)
    if not is_container:
        imported = jellyfin_viewings(user, [media.pk], include_source=summary)
        # Источники могут описывать один и тот же просмотр. Берём максимум счётчиков.
        completed = max(completed, imported.get(media.pk, (0, None))[0])
        if isinstance(media, Episode):
            # Ручные пересмотры хранятся только в KinoVuzol, поэтому добавляем их к счётчику Jellyfin.
            # Manual rewatches live in KinoVuzol, so add them to the Jellyfin count.
            manual_rewatches = completions.filter(is_rewatch=True, manually_completed=True).count()
            completed = max(completed, imported.get(media.pk, (0, None))[0] + manual_rewatches)
        has_active = has_active or live or (
            not completed and not cancelled and media.pk in partial_playback_items(user, [media.pk])
        )
        if has_active:
            cancelled = None
    first_viewing = is_container and inferred_first_viewing(
        completions.exclude(is_rewatch=True).count() if completed else 0, watched, len(episode_ids), total, terminal,
    )
    if first_viewing:
        completed += 1
    saved_plan = ViewingPlan.objects.filter(user=user, item_id=media.pk).first()
    plan = ViewingStatus(saved_plan.status) if saved_plan else None
    imported_date = max((entry[1] for entry in imported.values() if entry[1]), default=None)
    has_active = has_active or live
    status, second = viewing_statuses(
        active=has_active, live=live, latest=latest, completed=completed, watched=watched,
        available=len(episode_ids), total=total, terminal=terminal, is_container=is_container,
        plan=plan, decision=ViewingDecision.objects.filter(user=user, item_id=media.pk).first(),
        imported_date=None if is_container else imported_date, latest_episode_completion=latest_episode_completion,
        manually_completed=manually_completed,
    )
    if not summary:
        return (status, second) if include_rewatch else status
    if first_viewing:
        rewatch_dates = ViewingAttempt.objects.filter(
            user=user, item_id=OuterRef("item_id"), ended_at=OuterRef("last_played_at"),
            result=Result.COMPLETE, is_rewatch=True,
        )
        imported_first = dict(JellyfinViewingSummary.objects.filter(
            user=user, item_id__in=episode_ids,
        ).exclude(played=False, play_count=0).filter(~Exists(rewatch_dates)).order_by().values(
            "item_id",
        ).annotate(first=Min("last_played_at")).values_list("item_id", "first"))
        first_completions = dict(ViewingAttempt.objects.filter(
            user=user, item_id__in=episode_ids, result=Result.COMPLETE,
        ).exclude(is_rewatch=True).order_by().values("item_id").annotate(
            first=Min("ended_at"),
        ).values_list("item_id", "first"))
        first_dates = [
            min(filter(None, (first_completions.get(pk), imported_first.get(pk))), default=None)
            for pk in episode_ids
        ]
        if first_dates and all(first_dates):
            first_viewing_at = max(first_dates)
    parent_media = media.season if isinstance(media, Episode) else media.show if isinstance(media, Season) else None
    parent = ViewingAttempt.objects.filter(user=user, item_id=parent_media.pk, result=Result.ACTIVE).first() if parent_media else None
    last_watched = attempts.filter(result=Result.COMPLETE).order_by("-ended_at").values_list("ended_at", flat=True).first()
    last_watched = max(filter(None, (last_watched, imported_date)), default=None)
    if is_container:
        episode_date = ViewingAttempt.objects.filter(
            user=user, item_id__in=all_episodes(media).values("pk"), result=Result.COMPLETE, ended_at__isnull=False,
        ).order_by("-ended_at").values_list("ended_at", flat=True).first()
        last_watched = max(filter(None, (last_watched, episode_date)), default=None)
    can_abandon = not (completed or status in REWATCH_BASE_STATUSES or second == ViewingStatus.REWATCHING) and (
        has_active or status in {ViewingStatus.ACTIVE, ViewingStatus.CANCELLED}
    )
    can_mark_watched = (
        not live and (bool(episode_ids) or not total) and (has_active or status != ViewingStatus.COMPLETE)
        if is_container else not completed or has_active
    )
    episode_rewatch = {}
    rewatch_display = second.label if second else ""
    if isinstance(media, Episode) and completed:
        active_rewatch = bool(active and second == ViewingStatus.REWATCHING)
        last_rewatch = latest_episode_rewatch(user, media, completions)
        number = completed + active_rewatch
        if not active_rewatch and completed > 1:
            label = viewing_count_label(number)
            rewatch_display = rewatch_display or gettext("Пересмотрено")
        else:
            if (get_language() or "").split("-", 1)[0] == "en":
                number = ordinal(number)
            label = gettext("%(number)s-й раз") % {"number": number}
        episode_rewatch = {
            "active": active_rewatch,
            "label": label,
            "last": last_rewatch is not None,
            "state": f"{completed}:{active.pk if active else ''}:{last_rewatch[0].isoformat() if last_rewatch else ''}",
        }
    return {
        "can_mark_watched": can_mark_watched,
        "can_abandon": can_abandon,
        "last_watched": timezone.localtime(last_watched, ZoneInfo("Europe/Kyiv")).date() if last_watched else None,
        **status_fields(status, second), "completed": completed, "active": active, "cancelled": cancelled,
        "has_active": has_active,
        "live_playback": live,
        "can_rewatch": status in REWATCH_BASE_STATUSES,
        "episode_rewatch": episode_rewatch,
        "rewatch_display": rewatch_display,
        "is_container": is_container,
        "cancel_only": has_active or cancel_only(status),
        "plan_priority": saved_plan.priority if saved_plan else ViewingPriority.NORMAL,
        "priority_choices": ViewingPriority.choices,
        "plan": plan, "ordinal": completed + 1, "available": len(episode_ids), "watched": watched,
        "in_parent": attempts.filter(parent=parent, result=Result.COMPLETE).count() if parent else None,
        "progress": progress(active) if active and active.required_items else None,
        "first_viewing": first_viewing,
        "first_viewing_at": first_viewing_at if first_viewing else None,
        "history": attempts.order_by("-started_at", "-pk"),
        "jellyfin_history": (
            (sum(count > 0 for count, _ in imported.values()), imported_date)
            if is_container else imported.get(media.pk)
        ),
        "status_history": media.item.viewing_status_changes.filter(user=user).order_by("-changed_at", "-pk"),
        "unavailable": manual_viewing_restrictions(active=has_active, completed=status in REWATCH_BASE_STATUSES or completed, plan=plan),
    }


def viewing_decisions(user, item_ids):
    return {
        decision.item_id: decision
        for decision in ViewingDecision.objects.filter(user=user, item_id__in=item_ids)
    }


def viewing_statuses(*, active, latest, completed, watched=0, available=0, total=0,
                     terminal=True, is_container=False, plan=None, decision=None, imported_date=None, live=False,
                     latest_episode_completion=None, manually_completed=False):
    caught_up = available > 0 and watched == available
    manual_completion = manually_completed and (caught_up or total == 0)
    eligible = caught_up or manual_completion or (completed > 0 and not is_container)
    cancelled = not active and latest is not None and latest.result == Result.CANCELLED
    # Старые записи не помечены. Для них определяем пересмотр по имеющемуся прогрессу.
    # Legacy attempts have no flag. Infer a rewatch from the available progress.
    own_attempt = latest and latest.result == (Result.ACTIVE if active else Result.CANCELLED)
    rewatch = latest.is_rewatch if own_attempt and latest.is_rewatch is not None else bool(eligible or completed)
    active_rewatch = active and rewatch and (not is_container or own_attempt or (live and caught_up))
    current_decision = decision and (not imported_date or decision.decided_at >= imported_date)
    if active and not active_rewatch and not (is_container and caught_up and not own_attempt):
        status = ViewingStatus.ACTIVE
    elif manual_completion:
        status = ViewingStatus.COMPLETE
    elif caught_up:
        status = ViewingStatus.COMPLETE if terminal and total == available else ViewingStatus.CAUGHT_UP
    elif completed and not is_container:
        status = ViewingStatus.COMPLETE
    elif watched or completed:
        status = ViewingStatus.ACTIVE
    else:
        status = ViewingStatus.UNWATCHED
    if cancelled and not rewatch and not eligible:
        if current_decision and decision.status == ViewingStatus.ABANDONED:
            status = ViewingStatus.ABANDONED
        elif not (latest_episode_completion and latest.ended_at and latest_episode_completion > latest.ended_at):
            status = ViewingStatus.CANCELLED
    if plan == ViewingStatus.PLAN_WATCH and status in {
        ViewingStatus.UNWATCHED, ViewingStatus.CANCELLED, ViewingStatus.ABANDONED,
    }:
        status = plan
    second = None
    if active_rewatch:
        second = ViewingStatus.REWATCHING
    elif status in REWATCH_BASE_STATUSES:
        if plan == ViewingStatus.PLAN_REWATCH:
            second = plan
        elif current_decision:
            second = ViewingStatus(decision.status) if decision.status == ViewingStatus.NO_REWATCH else None
        elif cancelled and rewatch and (
            not imported_date or not latest.ended_at or latest.ended_at >= imported_date
        ):
            second = ViewingStatus.REWATCH_CANCELLED
    return status, second


def status_fields(status, second):
    return {
        "status": status.label,
        "status_code": status.value,
        "rewatch_status": second.label if second else None,
        "rewatch_status_code": second.value if second else None,
    }


def series_viewing_summaries(user, series_cards, priority):
    episodes_by_show = defaultdict(list)
    show_by_item = {show_id: show_id for show_id in series_cards}
    for season_id, show_id in Season.objects.filter(show_id__in=series_cards).values_list("pk", "show_id"):
        show_by_item[season_id] = show_id
    episodes = Episode.objects.filter(season__show_id__in=series_cards).select_related("season")
    for episode in episodes.prefetch_related("provider_cards"):
        show_id = episode.season.show_id
        episodes_by_show[show_id].append(episode)
        show_by_item[episode.pk] = show_id

    attempts = defaultdict(list)
    active_shows = set()
    last_watched = {}
    for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=show_by_item).order_by("-ended_at", "-pk"):
        attempts[attempt.item_id].append(attempt)
        if attempt.result == Result.ACTIVE:
            active_shows.add(show_by_item[attempt.item_id])
        if attempt.result == Result.COMPLETE and attempt.ended_at:
            last_watched.setdefault(show_by_item[attempt.item_id], attempt.ended_at)

    imported = jellyfin_viewings(user, show_by_item)
    for item_id, (_, date) in imported.items():
        show_id = show_by_item[item_id]
        if date and (show_id not in last_watched or date > last_watched[show_id]):
            last_watched[show_id] = date

    live_shows = {
        show_by_item[item_id]
        for item_id in live_playback_items(user, show_by_item)
    }
    plans = viewing_plans(user, series_cards)
    decisions = viewing_decisions(user, series_cards)
    summaries = {}
    for show_id, cards in series_cards.items():
        history = attempts[show_id]
        latest_attempt = next((attempt for attempt in history if attempt.result == Result.ACTIVE), None)
        latest_attempt = latest_attempt or (history[0] if history else None)
        live = show_id in live_shows
        active = live or show_id in active_shows
        completed = sum(attempt.result == Result.COMPLETE for attempt in history)
        episodes = episodes_by_show[show_id]
        available = released_episodes(episodes, priority)
        watched = sum(
            bool(imported.get(episode.pk, (0, None))[0])
            or any(attempt.result == Result.COMPLETE for attempt in attempts[episode.pk])
            for episode in available
        )
        show_status = next((card.status for card in cards if card.status), "")
        terminal = show_status in {"Ended", "Canceled"}
        if inferred_first_viewing(completed, watched, len(available), len(episodes), terminal):
            completed = 1
        episode_dates = [
            attempt.ended_at for episode in available for attempt in attempts[episode.pk]
            if attempt.result == Result.COMPLETE and attempt.ended_at
        ]
        episode_dates.extend(
            date for episode in available
            if (entry := imported.get(episode.pk)) and entry[0] and (date := entry[1])
        )
        status, second = viewing_statuses(
            active=active, live=live, latest=latest_attempt, completed=completed,
            watched=watched, available=len(available), total=len(episodes), terminal=terminal,
            is_container=True, plan=plans.get(show_id), decision=decisions.get(show_id),
            latest_episode_completion=max(episode_dates, default=None),
            manually_completed=any(
                attempt.result == Result.COMPLETE and attempt.manually_completed for attempt in history
            ),
        )
        latest = last_watched.get(show_id)
        summaries[show_id] = {
            **status_fields(status, second),
            "completed": completed,
            "last_watched": timezone.localtime(latest, ZoneInfo("Europe/Kyiv")).date() if latest else None,
        }
    return summaries


def progress(attempt):
    # Повторные просмотры одного эпизода или сезона сохраняются, но в прогрессе дают один пункт.
    # Keep repeated viewings in history and count each episode or season once toward progress.
    return attempt.parts.filter(
        result=Result.COMPLETE, item_id__in=attempt.required_items,
    ).values("item_id").distinct().count()


def finish(attempt, result, *, ended_at=None):
    attempt.result = result
    attempt.ended_at = ended_at or timezone.now()
    attempt.started_at = min(attempt.started_at, attempt.ended_at)
    attempt.save(update_fields=["result", "started_at", "ended_at"])


def start(user, media, parent, *, is_rewatch):
    rewatch_episode_ids = []
    if isinstance(media, (Season, TVShow)):
        episodes = available_episodes(media)
        if isinstance(media, Season) and parent and parent.rewatch_episode_ids:
            eligible_ids = set(parent.rewatch_episode_ids)
            episodes = [ep for ep in episodes if str(ep.pk) in eligible_ids]
        if isinstance(media, TVShow) and is_rewatch:
            rewatch_episode_ids = sorted(str(ep.pk) for ep in episodes)
        required = sorted({str(ep.pk if isinstance(media, Season) else ep.season_id) for ep in episodes})
        if not required:
            return None
    else:
        required = []
    ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
    ViewingDecision.objects.filter(user=user, item_id=media.pk).delete()
    return ViewingAttempt.objects.create(
        user=user, item_id=media.pk, parent=parent, required_items=required,
        is_rewatch=is_rewatch, rewatch_episode_ids=rewatch_episode_ids,
    )


def attempt_for_cancellation(user, media, current, parent=None):
    # Прогресс по эпизодам может существовать без отдельной попытки сезона или сериала.
    # Episode progress can exist without a separate season or show attempt.
    return current or start(user, media, parent, is_rewatch=False) or ViewingAttempt.objects.create(
        user=user, item_id=media.pk, parent=parent, is_rewatch=False,
    )


def sync_manual_viewing_with_jellyfin(user, item_ids, *, watched_on=None):
    if not item_ids:
        return
    settings = SiteSettings.get_solo()
    enabled = settings.jellyfin_sync_watched if watched_on is not None else settings.jellyfin_sync_unwatched
    if not enabled:
        return

    from integrations.jellyfin_import import JellyfinImportError
    from integrations.jellyfin_viewing import sync_jellyfin_played_status

    # При ошибке Jellyfin откатываем локальное изменение, чтобы его можно было повторить.
    # Roll back the local change on a Jellyfin error so the action can be retried.
    try:
        sync_jellyfin_played_status(settings, user, item_ids, watched_on=watched_on)
    except JellyfinImportError as error:
        message = (
            _("Не удалось отправить статус «Просмотрено» в Jellyfin.")
            if watched_on is not None else _("Не удалось отправить статус «Не просмотрено» в Jellyfin.")
        )
        raise ViewingActionUnavailable(message) from error


@transaction.atomic
def reset_viewing_history(user, media):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    targets = Q(pk=media.pk)
    if isinstance(media, TVShow):
        targets |= Q(season__show=media) | Q(episode__season__show=media)
    elif isinstance(media, Season):
        targets |= Q(episode__season=media)
    affected_items = list(MediaItem.objects.filter(targets).select_related("movie", "tv_show", "season", "episode"))
    item_ids = [item.pk for item in affected_items]
    if live_playback_items(user, item_ids):
        raise ViewingPlaybackActive
    affected = {item.pk: getattr(item, item.kind) for item in affected_items}
    if isinstance(media, Episode):
        affected.update({media.season_id: media.season, media.season.show_id: media.season.show})
    elif isinstance(media, Season):
        affected[media.show_id] = media.show
    previous = {
        pk: viewing_state(user, entry, summary=False, include_rewatch=True)
        for pk, entry in affected.items()
    }
    sync_manual_viewing_with_jellyfin(user, item_ids)
    for model in (ViewingAttempt, JellyfinViewingSummary, ViewingPlan, ViewingDecision):
        model.objects.filter(user=user, item_id__in=item_ids).delete()
    record_viewing_status_changes(user, affected.values(), previous)


def manual_viewing_end(raw_date):
    try:
        watched_on = date.fromisoformat(raw_date or "")
    except ValueError:
        raise ViewingActionUnavailable(_("Укажите дату просмотра.")) from None
    kyiv = ZoneInfo("Europe/Kyiv")
    now = timezone.now()
    if watched_on > timezone.localdate(now, kyiv):
        raise ViewingActionUnavailable(_("Дата просмотра не может быть в будущем."))
    # Для даты без времени полдень сохраняет выбранный день и при отображении, и в истории.
    # Noon preserves the selected calendar day when recording a date without a time.
    return min(now, datetime.combine(watched_on, time(12), tzinfo=kyiv))


@transaction.atomic
def update_viewing(user, media, operation, *, priority=None, watched_on=None):
    # Блокировка пользователя не даёт двум вкладкам одновременно изменить его попытки и историю.
    # Lock the user row so two tabs cannot update the same user's attempts and history concurrently.
    get_user_model().objects.select_for_update().get(pk=user.pk)
    if has_live_viewing_playback(user, media):
        raise ViewingPlaybackActive
    is_container = isinstance(media, (Season, TVShow))
    state = viewing_state(user, media)
    if state["has_active"] and operation not in {"cancel", "complete", "abandon", "resume", "set_watched"}:
        raise ViewingActionUnavailable(_("Есть активный просмотр"))
    restriction = state["unavailable"].get(operation)
    if restriction and not (operation == "cancel" and state["cancel_only"]):
        raise ViewingActionUnavailable(restriction)
    if operation == "set_unwatched":
        operation = "clear_plan"
    elif operation == "set_watched":
        operation = "clear_plan" if state["completed"] and not state["has_active"] else "complete"
    if operation in {"skip_rewatch", "reset_rewatch"} and not state["can_rewatch"]:
        raise ViewingActionUnavailable(_("Ещё не просмотрено"))
    if operation == "abandon" and not state["can_abandon"]:
        raise ViewingActionUnavailable(_("Это действие доступно для начатого первого просмотра."))
    if operation == "resume" and state["has_active"]:
        raise ViewingActionUnavailable(_("Есть активный просмотр"))
    if operation == "resume" and not state["cancelled"]:
        raise ViewingActionUnavailable(_("Нет прерванного просмотра."))
    if operation == "complete":
        if not state["can_mark_watched"]:
            raise ViewingActionUnavailable(_("Сейчас нельзя отметить просмотр вручную."))
        ended_at = manual_viewing_end(watched_on)

    lineage = [media]
    if isinstance(media, Episode):
        lineage.extend([media.season, media.season.show])
    elif isinstance(media, Season):
        lineage.append(media.show)
    previous = {
        item.pk: viewing_state(user, item, summary=False, include_rewatch=True) for item in lineage
    }
    active = {
        attempt.item_id: attempt
        for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=previous, result=Result.ACTIVE)
    }
    current = active.get(media.pk)
    parent = active.get(lineage[1].pk) if len(lineage) > 1 else None
    if isinstance(media, Episode) and parent and str(media.pk) not in parent.required_items:
        parent = None
    if operation == "complete" and isinstance(media, Episode) and current is None and parent is None and media.season_id not in active:
        show = media.season.show
        series_attempt = active.get(show.pk)
        if series_attempt is None and not ViewingAttempt.objects.filter(user=user, item_id=show.pk).exists():
            series_attempt = start(user, show, None, is_rewatch=previous[show.pk][0] in REWATCH_BASE_STATUSES)
        inside_rewatch = bool(series_attempt and series_attempt.rewatch_episode_ids)
        if inside_rewatch and str(media.pk) not in series_attempt.rewatch_episode_ids:
            series_attempt = None
        if series_attempt or (not inside_rewatch and not ViewingAttempt.objects.filter(
            user=user, item_id=media.season_id,
        ).exists()):
            parent = start(
                user, media.season, series_attempt,
                is_rewatch=inside_rewatch or previous[media.season_id][0] in REWATCH_BASE_STATUSES,
            )
    if operation in PLAN_OPERATIONS and not current:
        status = PLAN_OPERATIONS[operation]
        if status == ViewingStatus.PLAN_REWATCH and not state["can_rewatch"]:
            raise ViewingActionUnavailable(_("Ещё не просмотрено"))
        ViewingDecision.objects.filter(user=user, item_id=media.pk).delete()
        plan, created = ViewingPlan.objects.get_or_create(
            user=user, item_id=media.pk, defaults={"status": status, "priority": priority or ViewingPriority.NORMAL},
        )
        if not created:
            fields = []
            if plan.status != status:
                plan.status = status
                plan.added_at = timezone.now()
                fields.extend(("status", "added_at"))
            if priority is not None and plan.priority != priority:
                plan.priority = priority
                fields.append("priority")
            if fields:
                plan.save(update_fields=fields)
    elif operation == "clear_plan":
        ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
        if state["plan"] == ViewingStatus.PLAN_REWATCH:
            ViewingDecision.objects.update_or_create(user=user, item_id=media.pk, defaults={"status": ""})
    elif operation == "resume" and not current:
        current = ViewingAttempt.objects.filter(user=user, item_id=media.pk).order_by("-ended_at", "-pk").first()
        if current and current.result == Result.CANCELLED:
            current.result = Result.ACTIVE
            current.ended_at = None
            current.save(update_fields=["result", "ended_at"])
            ViewingDecision.objects.filter(user=user, item_id=media.pk).delete()
            ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
    elif operation in {"cancel", "abandon"} and (current or state["cancel_only"]):
        if current is None and state["rewatch_status_code"] == ViewingStatus.REWATCHING:
            current = start(user, media, parent, is_rewatch=True)
        current = attempt_for_cancellation(user, media, current, parent)
        cancelled_plan_items = [media.pk]
        if isinstance(media, TVShow) and not current.is_rewatch:
            seasons = media.seasons.prefetch_related("provider_cards")
            season_attempts = {
                attempt.item_id: attempt
                for attempt in ViewingAttempt.objects.filter(item__season__show=media, user=user, result=Result.ACTIVE)
            }
            for season in seasons:
                statuses = viewing_state(user, season, summary=False, include_rewatch=True)
                if season.pk in season_attempts or cancel_only(statuses[0]):
                    lineage.append(season)
                    previous[season.pk] = statuses
                    attempt_for_cancellation(user, season, season_attempts.get(season.pk), current)
                    cancelled_plan_items.append(season.pk)
        targets = Q(pk=current.pk)
        if current.is_rewatch:
            targets |= Q(parent=current) | Q(parent__parent=current)
        elif is_container:
            targets |= viewing_descendants(media)
        cancelled = ViewingAttempt.objects.filter(targets, user=user, result=Result.ACTIVE)
        for attempt in cancelled.exclude(pk=current.pk).select_related("item"):
            child = getattr(attempt.item, attempt.item.kind)
            if child.pk not in previous:
                lineage.append(child)
                previous[child.pk] = viewing_state(user, child, summary=False, include_rewatch=True)
            if isinstance(media, TVShow) and isinstance(child, Episode) and child.season_id not in previous:
                lineage.append(child.season)
                previous[child.season_id] = viewing_state(user, child.season, summary=False, include_rewatch=True)
        ViewingPlan.objects.filter(user=user, item_id__in=cancelled_plan_items).delete()
        cancelled.update(result=Result.CANCELLED, ended_at=timezone.now())
        if not is_container:
            # Останавливаем локальный прогресс Jellyfin, не меняя завершённые просмотры.
            # Clear the local Jellyfin resume position while keeping completed viewings.
            JellyfinViewingSummary.objects.filter(
                user=user, item_id=media.pk, position_ticks__gt=0,
            ).update(position_ticks=0)
        if isinstance(media, Season) and previous[media.show_id][1] != ViewingStatus.REWATCHING and (
            cancel_only(previous[media.show_id][0])
        ):
            siblings = media.show.seasons.exclude(pk=media.pk).prefetch_related("provider_cards")
            if not any(cancel_only(viewing_state(user, season, summary=False)) for season in siblings):
                show_attempt = attempt_for_cancellation(user, media.show, parent)
                ViewingPlan.objects.filter(user=user, item_id=media.show_id).delete()
                finish(show_attempt, Result.CANCELLED)
    elif operation == "complete":
        if is_container:
            watched_ids = complete_container(user, media, ended_at, lineage, previous, parent)
        else:
            current = current or start(user, media, parent, is_rewatch=state["can_rewatch"])
            if isinstance(media, Episode) and current.is_rewatch:
                complete_manual_episode_rewatch(current, ended_at=ended_at)
                watched_ids = []
            else:
                complete_attempt(current, ended_at=ended_at)
                watched_ids = [media.pk]
        sync_manual_viewing_with_jellyfin(user, watched_ids, watched_on=ended_at)

    if operation in DECISION_OPERATIONS:
        ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
        ViewingDecision.objects.update_or_create(
            user=user, item_id=media.pk, defaults={"status": DECISION_OPERATIONS[operation]},
        )

    record_viewing_status_changes(user, lineage, previous)


def complete_container(user, media, ended_at, lineage, previous, parent):
    episodes = available_episodes(media)
    episode_ids = [episode.pk for episode in episodes]
    if live_playback_items(user, episode_ids):
        raise ViewingPlaybackActive
    seasons = {episode.season_id: episode.season for episode in episodes}
    targets = {media.pk: media, **seasons}
    active = {
        attempt.item_id: attempt for attempt in ViewingAttempt.objects.filter(
            user=user, item_id__in=[*targets, *episode_ids], result=Result.ACTIVE,
        )
    }
    already_watched = set(ViewingAttempt.objects.filter(
        user=user, item_id__in=episode_ids, result=Result.COMPLETE,
    ).values_list("item_id", flat=True))
    already_watched.update(pk for pk, (count, _) in jellyfin_viewings(user, episode_ids).items() if count)
    episodes_to_complete = [
        episode for episode in episodes if episode.pk in active or episode.pk not in already_watched
    ]
    done_seasons = set(ViewingAttempt.objects.filter(
        user=user, item_id__in=seasons, result=Result.COMPLETE,
    ).values_list("item_id", flat=True))
    changed_seasons = {episode.season_id for episode in episodes_to_complete}
    containers = [media, *(
        season for pk, season in seasons.items() if pk != media.pk and (
            pk in active or pk in changed_seasons or pk not in done_seasons
        )
    )]
    for entry in [*containers, *episodes_to_complete]:
        if entry.pk not in previous:
            previous[entry.pk] = viewing_state(user, entry, summary=False, include_rewatch=True)
            lineage.append(entry)

    # Явная отметка хранится в истории сезона и сериала. Даты уже просмотренных
    # эпизодов сохраняются, если для них не завершён активный просмотр.
    # Store the explicit completion in season and show history. Preserve earlier
    # episode dates unless an active attempt is being completed.
    container_attempts = {}
    for entry in containers:
        if entry.pk == media.pk:
            entry_parent = parent
            if parent and str(media.pk) not in parent.required_items:
                entry_parent = None
        else:
            entry_parent = container_attempts[media.pk]
        attempt = active.get(entry.pk)
        if attempt is None:
            attempt = ViewingAttempt.objects.create(
                user=user, item_id=entry.pk, parent=entry_parent,
                is_rewatch=previous[entry.pk][1] == ViewingStatus.REWATCHING,
            )
        attempt.manually_completed = True
        attempt.save(update_fields=["manually_completed"])
        container_attempts[entry.pk] = attempt
        if entry.pk != media.pk:
            finish(attempt, Result.COMPLETE, ended_at=ended_at)

    new_attempts = []
    for episode in episodes_to_complete:
        attempt = active.get(episode.pk)
        if attempt:
            finish(attempt, Result.COMPLETE, ended_at=ended_at)
        else:
            new_attempts.append(ViewingAttempt(
                user=user, item_id=episode.pk, parent=container_attempts[episode.season_id],
                result=Result.COMPLETE, ended_at=ended_at, is_rewatch=False,
            ))
    ViewingAttempt.objects.bulk_create(new_attempts)
    ViewingAttempt.objects.filter(pk__in=[attempt.pk for attempt in new_attempts]).update(started_at=ended_at)
    complete_attempt(container_attempts[media.pk], ended_at=ended_at)
    affected_ids = [*container_attempts, *(episode.pk for episode in episodes_to_complete)]
    ViewingPlan.objects.filter(user=user, item_id__in=affected_ids, status=ViewingStatus.PLAN_WATCH).delete()
    ViewingDecision.objects.filter(user=user, item_id__in=affected_ids, status=ViewingStatus.ABANDONED).delete()
    return [episode.pk for episode in episodes_to_complete]


def complete_attempt(attempt, *, ended_at=None):
    finish(attempt, Result.COMPLETE, ended_at=ended_at)
    completed = [attempt.item_id]
    parent = attempt.parent
    while parent and parent.result == Result.ACTIVE and parent.required_items:
        if progress(parent) != len(parent.required_items):
            break
        latest_part = parent.parts.filter(result=Result.COMPLETE).aggregate(latest=Max("ended_at"))["latest"]
        finish(parent, Result.COMPLETE, ended_at=latest_part)
        completed.append(parent.item_id)
        parent = parent.parent
    return completed


def start_rewatch(user, media, *, started_at=None, open_first_pass=False):
    item_ids = [media.pk]
    if isinstance(media, Episode):
        item_ids.extend((media.season_id, media.season.show_id))
    active = {
        attempt.item_id: attempt
        for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=item_ids, result=Result.ACTIVE)
    }
    current = active.get(media.pk)
    if not current and started_at and ViewingAttempt.objects.filter(
        user=user, item_id=media.pk, result=Result.COMPLETE, ended_at__gte=started_at,
    ).exists():
        return None
    is_rewatch = current.is_rewatch if current else viewing_state(user, media, summary=False) in REWATCH_BASE_STATUSES
    allow_first_episode = open_first_pass and isinstance(media, Episode)
    if not (current or is_rewatch or allow_first_episode):
        return None

    parent = None
    if isinstance(media, Episode):
        season = media.season
        parent = active.get(season.pk)
        show = active.get(season.show_id)
        if parent is None and (allow_first_episode or (not current and not show)):
            # Первый доступный эпизод открывает сеанс сезона, если сейчас нет открытого прохода.
            # The first available episode opens a season session when no pass is already active.
            first = min(available_episodes(season), key=lambda episode: episode.number, default=None)
            if first and first.pk == media.pk and (
                not show or not show.rewatch_episode_ids or str(media.pk) in show.rewatch_episode_ids
            ):
                season_rewatch = viewing_state(user, season, summary=False) in REWATCH_BASE_STATUSES
                if allow_first_episode or season_rewatch:
                    if not show and season.number == 1:
                        # Новый проход первого сезона открывает проход сериала.
                        # A new pass of season one opens a pass of the series.
                        show_rewatch = viewing_state(user, season.show, summary=False) in REWATCH_BASE_STATUSES
                        show = start(user, season.show, None, is_rewatch=show_rewatch)
                        if show and started_at:
                            show.started_at = started_at
                            show.save(update_fields=["started_at"])
                    parent = start(user, season, show, is_rewatch=season_rewatch or bool(show and show.is_rewatch))
        if parent is None and show and is_rewatch and not current:
            if not show.rewatch_episode_ids or str(media.pk) in show.rewatch_episode_ids:
                parent = start(user, season, show, is_rewatch=True)
        if parent and started_at and season.pk not in active:
            parent.started_at = started_at
            parent.save(update_fields=["started_at"])
        if parent and str(media.pk) not in parent.required_items:
            parent = None

    if current:
        if parent and not current.parent_id and (is_rewatch or allow_first_episode):
            current.parent = parent
            current.save(update_fields=["parent"])
        return current
    if not (is_rewatch or parent):
        return None
    attempt = start(user, media, parent, is_rewatch=is_rewatch)
    if started_at:
        attempt.started_at = started_at
        attempt.save(update_fields=["started_at"])
    return attempt


def latest_episode_rewatch(user, episode, completions):
    attempt = completions.filter(is_rewatch=True, ended_at__isnull=False).order_by("-ended_at", "-pk").first()
    imported = JellyfinViewingSummary.objects.filter(
        user=user, item_id=episode.pk, play_count__gt=1, last_played_at__isnull=False,
    ).order_by("-last_played_at").values_list("last_played_at", flat=True).first()
    if attempt and (not imported or attempt.ended_at >= imported):
        return attempt.ended_at, attempt
    if imported and not completions.filter(ended_at=imported).exists():
        return imported, None
    return (attempt.ended_at, attempt) if attempt else None


def complete_manual_episode_rewatch(attempt, *, ended_at=None):
    attempt.is_rewatch = True
    attempt.manually_completed = True
    attempt.save(update_fields=["is_rewatch", "manually_completed"])
    complete_attempt(attempt, ended_at=ended_at)
    # Импорт может повторно прислать сеанс, который пользователь уже завершил вручную.
    # An import may resend a session the user already completed manually.
    JellyfinViewingSummary.objects.filter(user=attempt.user, item_id=attempt.item_id).update(
        position_ticks=0, position_source_id=None,
        ignore_snapshot_through=Greatest("ignore_snapshot_through", Value(timezone.now())),
    )


@transaction.atomic
def update_episode_rewatch(user, episode, *, undo, expected_state):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    if has_live_viewing_playback(user, episode):
        raise ViewingPlaybackActive
    state = viewing_state(user, episode)
    controls = state["episode_rewatch"]
    if not controls or controls["state"] != expected_state:
        raise ViewingActionUnavailable(_("Статус просмотра изменился. Повторите действие."))

    lineage = (episode, episode.season, episode.season.show)
    previous = {media.pk: viewing_state(user, media, summary=False, include_rewatch=True) for media in lineage}
    if undo:
        remove_episode_rewatch(user, episode)
    else:
        attempt = start_rewatch(user, episode)
        if not attempt or not (attempt.is_rewatch or controls["active"]):
            raise ViewingActionUnavailable(_("Недопустимое действие просмотра."))
        complete_manual_episode_rewatch(attempt)
    record_viewing_status_changes(user, lineage, previous)


def remove_episode_rewatch(user, episode):
    history = ViewingAttempt.objects.filter(user=user, item_id=episode.pk, result=Result.COMPLETE)
    target = latest_episode_rewatch(user, episode, history)
    if target is None:
        raise ViewingActionUnavailable(_("Недопустимое действие просмотра."))
    ended_at, attempt = target
    remove_episode_viewing(user, episode, history, ended_at, attempt)


@transaction.atomic
def delete_season_episode_viewing(user, season, attempt_id=None, *, group=False, outside=False, episode=None):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    history = ViewingAttempt.objects.filter(user=user, result=Result.COMPLETE, item__episode__season=season)
    if episode is not None:
        history = history.filter(item_id=episode.pk)
    if outside:
        targets = list(history.exclude(parent__item_id=season.pk).select_related(
            "item__episode", "parent",
        ).order_by(F("ended_at").desc(nulls_last=True), "-pk"))
    else:
        attempt = history.select_related("item__episode", "parent").filter(pk=attempt_id).first()
        if attempt is None:
            raise ViewingActionUnavailable(_("Статус просмотра изменился. Повторите действие."))
        targets = [attempt]
        if group:
            # Запись из сеанса задаёт его границы. Остальные записи входят в общий блок вне сеанса.
            # A linked entry identifies its session. Other entries share the outside-session group.
            group_history = history.filter(item_id=attempt.item_id)
            if attempt.parent_id and attempt.parent.item_id == season.pk:
                group_history = group_history.filter(parent_id=attempt.parent_id)
            else:
                group_history = group_history.exclude(parent__item_id=season.pk)
            targets = list(group_history.select_related(
                "item__episode", "parent",
            ).order_by(F("ended_at").desc(nulls_last=True), "-pk"))
    if not targets:
        return
    episodes = {target.item_id: target.item.episode for target in targets}
    if live_playback_items(user, episodes):
        raise ViewingPlaybackActive
    lineage = (*episodes.values(), season, season.show)
    previous = {media.pk: viewing_state(user, media, summary=False, include_rewatch=True) for media in lineage}
    for target in targets:
        remove_episode_viewing(
            user, episodes[target.item_id], history.filter(item_id=target.item_id),
            target.ended_at, target, allow_first=True,
        )
    record_viewing_status_changes(user, lineage, previous)


@transaction.atomic
def unlink_viewing_attempt(user, media, attempt_id, *, group=False):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    attempts = ViewingAttempt.objects.filter(user=user)
    if isinstance(media, TVShow):
        scope = Q(item__season__show=media, parent__item_id=media.pk) | Q(
            item__episode__season__show=media, parent__item_id=F("item__episode__season_id"),
        )
    elif isinstance(media, Season):
        scope = Q(item_id=media.pk, parent__item_id=media.show_id) | Q(
            item__episode__season=media, parent__item_id=media.pk,
        )
    else:
        scope = Q(item_id=media.pk, parent__item_id=media.season_id)
    attempt = attempts.filter(scope, pk=attempt_id).select_related(
        "parent", "item__season__show", "item__episode__season__show",
    ).first()
    if attempt is None:
        raise ViewingActionUnavailable(_("Статус просмотра изменился. Повторите действие."))
    entry = getattr(attempt.item, attempt.item.kind)
    if group and (not isinstance(entry, Episode) or attempt.result != Result.COMPLETE):
        raise ViewingActionUnavailable(_("Недопустимое действие просмотра."))
    if has_live_viewing_playback(user, entry):
        raise ViewingPlaybackActive
    season = entry.season if isinstance(entry, Episode) else entry
    lineage = {entry.pk: entry, season.pk: season, season.show_id: season.show}
    previous = {pk: viewing_state(user, item, summary=False, include_rewatch=True) for pk, item in lineage.items()}
    targets = attempts.filter(pk=attempt.pk)
    if group:
        targets = attempts.filter(item_id=attempt.item_id, parent_id=attempt.parent_id, result=Result.COMPLETE)
    targets.update(parent=None)
    refresh_parent_viewing(attempt.parent)
    record_viewing_status_changes(user, lineage.values(), previous)


@transaction.atomic
def delete_viewing_session(user, media, attempt_id=None, *, outside=False):
    get_user_model().objects.select_for_update().get(pk=user.pk)
    attempts = ViewingAttempt.objects.filter(user=user)
    if outside:
        roots = attempts.filter(item__season__show=media).exclude(parent__item_id=media.pk)
    else:
        scope = Q(item_id=media.pk)
        if isinstance(media, TVShow):
            scope |= Q(item__season__show=media)
        roots = attempts.filter(scope, pk=attempt_id)
        if not roots.exists():
            raise ViewingActionUnavailable(_("Статус просмотра изменился. Повторите действие."))
    root_ids = list(roots.values_list("pk", flat=True))
    descendants = Q(parent_id__in=root_ids) | Q(parent__parent_id__in=root_ids)
    episodes = attempts.filter(item__kind=MediaKind.EPISODE)
    episode_scope = descendants
    if outside:
        episode_scope |= Q(item__episode__season__show=media) & ~Q(
            parent__item_id=F("item__episode__season_id"),
        )
    targets = list(episodes.filter(episode_scope).select_related(
        "item__episode__season__show", "parent",
    ).order_by(F("ended_at").desc(nulls_last=True), "-pk"))
    containers = attempts.filter(Q(pk__in=root_ids) | descendants).exclude(item__kind=MediaKind.EPISODE)
    container_rows = list(containers.select_related("item__season__show", "item__tv_show"))
    affected = {entry.item_id: getattr(entry.item, entry.item.kind) for entry in container_rows}
    for target in targets:
        episode = target.item.episode
        affected.update({episode.pk: episode, episode.season_id: episode.season, episode.season.show_id: episode.season.show})
    for entry in tuple(affected.values()):
        if isinstance(entry, Season):
            affected[entry.show_id] = entry.show
    if any(has_live_viewing_playback(user, entry) for entry in affected.values()):
        raise ViewingPlaybackActive
    previous = {pk: viewing_state(user, entry, summary=False, include_rewatch=True) for pk, entry in affected.items()}
    for target in targets:
        history = episodes.filter(item_id=target.item_id, result=Result.COMPLETE)
        remove_episode_viewing(
            user, target.item.episode, history,
            target.ended_at if target.result == Result.COMPLETE else None, target, allow_first=True,
        )
    container_ids = {entry.pk for entry in container_rows}
    remaining_parents = {entry.parent_id for entry in container_rows if entry.parent_id} - container_ids
    attempts.filter(pk__in=container_ids).delete()
    for parent in attempts.filter(pk__in=remaining_parents):
        refresh_parent_viewing(parent)
    record_viewing_status_changes(user, affected.values(), previous)


def remove_episode_viewing(user, episode, history, ended_at, attempt, *, allow_first=False):
    remaining = history.exclude(pk=attempt.pk) if attempt else history
    if ended_at and (not attempt or not attempt.manually_completed) and not remaining.filter(ended_at=ended_at).exists():
        previous_date = history.filter(ended_at__lt=ended_at).exclude(
            is_rewatch=True, manually_completed=True,
        ).aggregate(last=Max("ended_at"))["last"]
        summaries = JellyfinViewingSummary.objects.filter(
            user=user, item_id=episode.pk, last_played_at=ended_at,
        )
        if not allow_first:
            summaries = summaries.filter(play_count__gt=1)
        for summary in summaries:
            summary.play_count = max(0, max(summary.play_count, int(summary.played)) - 1)
            summary.played = bool(summary.play_count)
            summary.last_played_at = previous_date if summary.played else None
            summary.last_played_source = ""
            summary.ignore_snapshot_through = max(filter(None, (ended_at, summary.ignore_snapshot_through)))
            summary.save(update_fields=["played", "play_count", "last_played_at", "last_played_source", "ignore_snapshot_through"])

    parent = attempt.parent if attempt else None
    if attempt:
        attempt.delete()
    refresh_parent_viewing(parent)


def refresh_parent_viewing(parent):
    while parent and parent.result == Result.COMPLETE and parent.required_items:
        if progress(parent) == len(parent.required_items):
            latest = parent.parts.filter(result=Result.COMPLETE).aggregate(last=Max("ended_at"))["last"]
            finish(parent, Result.COMPLETE, ended_at=latest)
            parent = parent.parent
            continue
        # Если уже идёт следующий проход, нельзя открыть второй активный пересмотр.
        # If the next pass is already in progress, keep a single active rewatch.
        if ViewingAttempt.objects.filter(user_id=parent.user_id, item_id=parent.item_id, result=Result.ACTIVE).exists():
            parent.result = Result.CANCELLED
        else:
            parent.result = Result.ACTIVE
            parent.ended_at = None
        parent.save(update_fields=["result", "ended_at"])
        parent = parent.parent


def complete_jellyfin_attempt(user, media, finished_at, previous):
    active = {
        attempt.item_id: attempt
        for attempt in ViewingAttempt.objects.filter(
            user=user, item_id__in=previous, result=Result.ACTIVE,
        )
    }
    attempt = active.get(media.pk)
    if attempt and attempt.started_at > finished_at:
        return
    if attempt is None and isinstance(media, Episode):
        # Если запущен пересмотр сериала, новый эпизод не входит в его сохранённый список.
        # A new episode is outside the snapshot of a show rewatch already in progress.
        episode_id = str(media.pk)
        season = active.get(media.season_id)
        show = active.get(media.season.show_id)
        if season is None and show and show.started_at <= finished_at and (
            not show.rewatch_episode_ids or episode_id in show.rewatch_episode_ids
        ):
            season = start(
                user, media.season, show,
                is_rewatch=bool(show.is_rewatch or previous[media.season_id][0] in REWATCH_BASE_STATUSES),
            )
        elif season and season.started_at > finished_at:
            return
        if season and episode_id in season.required_items:
            attempt = start(user, media, season, is_rewatch=previous[media.pk][0] in REWATCH_BASE_STATUSES)
    if attempt:
        return complete_attempt(attempt, ended_at=finished_at)
    return []


def record_viewing_status_changes(user, media, previous):
    for item in media:
        status, rewatch = viewing_state(user, item, summary=False, include_rewatch=True)
        old_status, old_rewatch = previous[item.pk]
        if status != old_status:
            item.item.viewing_status_changes.create(user=user, previous=old_status, current=status)
        if rewatch != old_rewatch:
            item.item.viewing_status_changes.create(
                user=user, previous=old_rewatch or old_status, current=rewatch or status,
            )
