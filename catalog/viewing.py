from collections import defaultdict
from datetime import timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Episode, JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection, Season, SiteSettings, TVShow, ViewingAttempt, ViewingPlan, ViewingPriority, ViewingStatus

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


def has_live_playback(user, item_id):
    return item_id in live_playback_items(user, [item_id])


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
MANUAL_VIEWING_OPERATIONS = {"cancel", "complete", "clear_plan", *PLAN_OPERATIONS}
CLIENT_VIEWING_OPERATIONS = {"cancel", "set_unwatched", "set_watched", *PLAN_OPERATIONS}
CONTAINER_VIEWING_OPERATIONS = (MANUAL_VIEWING_OPERATIONS - {"complete"}) | {"start", "resume"}


def parse_viewing_priority(value):
    return next((priority for priority in ViewingPriority if str(priority.value) == value), None)


def viewing_plans(user, item_ids):
    return {
        item_id: ViewingStatus(status)
        for item_id, status in ViewingPlan.objects.filter(user=user, item_id__in=item_ids).values_list("item_id", "status")
    }


def jellyfin_viewings(user, item_ids):
    rows = JellyfinViewingSummary.objects.filter(user=user, item_id__in=item_ids).values("item_id").annotate(
        count=Max("play_count"),
        played=Max("play_count", filter=Q(played=True)),
        last=Max("last_played_at"),
    )
    return {
        row["item_id"]: (max(row["count"], int(row["played"] is not None)), row["last"])
        for row in rows
    }


def episode_viewing_history(user, media):
    episodes = list(all_episodes(media).select_related("season").order_by("season__number", "number", "pk"))
    episode_ids = [episode.pk for episode in episodes]
    imported = jellyfin_viewings(user, episode_ids)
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


def inferred_first_viewing(completed, watched, available, total, terminal):
    # Полный набор эпизодов подтверждает первый просмотр, но не число повторов.
    return completed == 0 and terminal and 0 < watched == available == total


def viewing_descendants(media):
    if isinstance(media, Season):
        return Q(item__episode__season=media)
    return Q(item__season__show=media) | Q(item__episode__season__show=media)


def cancel_only(status):
    return status in {ViewingStatus.ACTIVE, ViewingStatus.REWATCHING}


def viewing_state(user, media, *, summary=True):
    attempts = ViewingAttempt.objects.filter(user=user, item_id=media.pk)
    active = attempts.filter(result=Result.ACTIVE).first()
    has_active = active is not None
    if not has_active and isinstance(media, (Season, TVShow)):
        has_active = ViewingAttempt.objects.filter(viewing_descendants(media), user=user, result=Result.ACTIVE).exists()
    completed = attempts.filter(result=Result.COMPLETE).count()
    cancelled = attempts.order_by("-ended_at", "-pk").first() if not has_active else None
    if cancelled and cancelled.result != Result.CANCELLED:
        cancelled = None
    imported = {}
    total = 0
    if isinstance(media, (Season, TVShow)):
        episodes = available_episodes(media)
        episode_ids = {episode.pk for episode in episodes}
        imported = jellyfin_viewings(user, episode_ids)
        watched_ids = set(ViewingAttempt.objects.filter(
            user=user, item_id__in=episode_ids, result=Result.COMPLETE,
        ).values_list("item_id", flat=True))
        watched = len(watched_ids | {pk for pk, (count, _) in imported.items() if count})
        if isinstance(media, Season):
            # Сверяем число эпизодов сезона с карточками провайдеров, чтобы не засчитать неполный импорт.
            # Compare the season's episode count with provider cards so a partial import is not counted as complete.
            total = max([
                media.episodes.count(),
                *(card.episode_count or 0 for card in media.provider_cards.all()),
            ])
            terminal = 0 < total == len(episode_ids)
        else:
            show_status = next((card.status for card in media.provider_cards.all() if card.status), "")
            terminal = show_status in {"Ended", "Canceled"}
            if terminal and episode_ids and watched == len(episode_ids):
                total = all_episodes(media).count()
    else:
        episode_ids, watched, terminal = set(), 0, True

    is_container = isinstance(media, (Season, TVShow))
    if not is_container:
        imported = jellyfin_viewings(user, [media.pk])
        # Источники могут описывать один и тот же просмотр. Берём максимум счётчиков.
        completed = max(completed, imported.get(media.pk, (0, None))[0])
        has_active = has_active or has_live_playback(user, media.pk) or (
            not completed and not cancelled and media.pk in partial_playback_items(user, [media.pk])
        )
        if has_active:
            cancelled = None
    first_viewing = is_container and inferred_first_viewing(completed, watched, len(episode_ids), total, terminal)
    if first_viewing:
        completed = 1
    status = status_from_progress(
        has_active, completed, cancelled, watched, len(episode_ids), total, terminal, is_container=is_container,
    )

    saved_plan = ViewingPlan.objects.filter(user=user, item_id=media.pk).first()
    plan = ViewingStatus(saved_plan.status) if saved_plan else None
    status = status_with_plan(status, plan, has_active=has_active)
    if not summary:
        return status
    parent_media = media.season if isinstance(media, Episode) else media.show if isinstance(media, Season) else None
    parent = ViewingAttempt.objects.filter(user=user, item_id=parent_media.pk, result=Result.ACTIVE).first() if parent_media else None
    last_watched = attempts.filter(result=Result.COMPLETE).order_by("-ended_at").values_list("ended_at", flat=True).first()
    imported_date = max((date for _, date in imported.values() if date), default=None)
    last_watched = max(filter(None, (last_watched, imported_date)), default=None)
    if is_container:
        episode_date = ViewingAttempt.objects.filter(
            user=user, item_id__in=all_episodes(media).values("pk"), result=Result.COMPLETE, ended_at__isnull=False,
        ).order_by("-ended_at").values_list("ended_at", flat=True).first()
        last_watched = max(filter(None, (last_watched, episode_date)), default=None)
    return {
        "last_watched": timezone.localtime(last_watched, ZoneInfo("Europe/Kyiv")).date() if last_watched else None,
        "status": status.label, "status_code": status.value, "completed": completed, "active": active, "cancelled": cancelled,
        "is_container": is_container,
        "cancel_only": cancel_only(status),
        "plan_priority": saved_plan.priority if saved_plan else ViewingPriority.NORMAL,
        "priority_choices": ViewingPriority.choices,
        "plan": plan, "ordinal": completed + 1, "available": len(episode_ids), "watched": watched,
        "in_parent": attempts.filter(parent=parent, result=Result.COMPLETE).count() if parent else None,
        "progress": progress(active) if active and active.required_items else None,
        "first_viewing": first_viewing,
        "history": attempts.order_by("-started_at", "-pk"),
        "jellyfin_history": (
            (sum(count > 0 for count, _ in imported.values()), imported_date)
            if is_container else imported.get(media.pk)
        ),
        "status_history": media.item.viewing_status_changes.filter(user=user).order_by("-changed_at", "-pk"),
        "unavailable": manual_viewing_restrictions(active=has_active, completed=completed, plan=plan) if not is_container else {},
    }


def status_from_progress(active, completed, cancelled, watched, available, total, terminal, *, is_container):
    if active and completed:
        status = ViewingStatus.REWATCHING
    elif active:
        status = ViewingStatus.ACTIVE
    elif available and watched == available:
        status = ViewingStatus.COMPLETE if terminal and total == available else ViewingStatus.CAUGHT_UP
    elif completed and not is_container:
        status = ViewingStatus.COMPLETE
    elif watched or completed:
        status = ViewingStatus.ACTIVE
    else:
        status = ViewingStatus.UNWATCHED
    if cancelled and (is_container or not completed):
        status = ViewingStatus.CANCELLED

    return status


def status_with_plan(status, plan, *, has_active):
    # План первого просмотра не перекрывает фактический прогресс.
    # A plan to watch does not hide actual viewing progress.
    if has_active or (
        plan == ViewingStatus.PLAN_WATCH
        and status not in {ViewingStatus.UNWATCHED, ViewingStatus.CANCELLED}
    ):
        return status
    return plan or status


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

    plans = viewing_plans(user, series_cards)
    summaries = {}
    for show_id, cards in series_cards.items():
        history = attempts[show_id]
        active = show_id in active_shows
        completed = sum(attempt.result == Result.COMPLETE for attempt in history)
        cancelled = not active and bool(history) and history[0].result == Result.CANCELLED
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
        status = status_from_progress(
            active, completed, cancelled, watched, len(available), len(episodes),
            terminal, is_container=True,
        )
        status = status_with_plan(status, plans.get(show_id), has_active=active)
        latest = last_watched.get(show_id)
        summaries[show_id] = {
            "status_code": status.value,
            "status": status.label,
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


def finish(attempt, result):
    attempt.result = result
    attempt.ended_at = timezone.now()
    attempt.save(update_fields=["result", "ended_at"])


def start(user, media, parent):
    if isinstance(media, (Season, TVShow)):
        episodes = available_episodes(media)
        required = sorted({str(ep.pk if isinstance(media, Season) else ep.season_id) for ep in episodes})
        if not required:
            return None
    else:
        required = []
    ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
    return ViewingAttempt.objects.create(user=user, item_id=media.pk, parent=parent, required_items=required)


def attempt_for_cancellation(user, media, current, parent=None):
    # Прогресс по эпизодам может существовать без отдельной попытки сезона или сериала.
    # Episode progress can exist without a separate season or show attempt.
    return current or start(user, media, parent) or ViewingAttempt.objects.create(
        user=user, item_id=media.pk, parent=parent,
    )


@transaction.atomic
def update_viewing(user, media, operation, *, priority=None, client=False):
    # Блокировка пользователя не даёт двум вкладкам одновременно изменить его попытки и историю.
    # Lock the user row so two tabs cannot update the same user's attempts and history concurrently.
    get_user_model().objects.select_for_update().get(pk=user.pk)
    if has_live_playback(user, media.pk):
        raise ViewingPlaybackActive
    is_container = isinstance(media, (Season, TVShow))
    needs_leaf_state = not is_container and operation in CLIENT_VIEWING_OPERATIONS | {"clear_plan"}
    state = viewing_state(user, media) if client or needs_leaf_state else None
    if client and cancel_only(state["status_code"]) and operation != "cancel":
        raise ViewingActionUnavailable(_("Есть активный просмотр"))
    if needs_leaf_state:
        reason = state["unavailable"].get(operation)
        if reason:
            raise ViewingActionUnavailable(reason)
        if operation == "set_unwatched":
            operation = "clear_plan"
        elif operation == "set_watched":
            operation = "clear_plan" if state["completed"] and not state["active"] else "complete"
    lineage = [media]
    if isinstance(media, Episode):
        lineage.extend([media.season, media.season.show])
    elif isinstance(media, Season):
        lineage.append(media.show)
    previous = {item.pk: viewing_state(user, item, summary=False) for item in lineage}
    active = {
        attempt.item_id: attempt
        for attempt in ViewingAttempt.objects.filter(user=user, item_id__in=previous, result=Result.ACTIVE)
    }
    current = active.get(media.pk)
    parent = active.get(lineage[1].pk) if len(lineage) > 1 else None
    if operation in {"start", "complete"} and isinstance(media, Episode) and current is None and parent is None:
        show = media.season.show
        series_attempt = active.get(show.pk)
        if series_attempt is None and not ViewingAttempt.objects.filter(user=user, item_id=show.pk).exists():
            series_attempt = start(user, show, None)
        if series_attempt or not ViewingAttempt.objects.filter(user=user, item_id=media.season_id).exists():
            parent = start(user, media.season, series_attempt)
    if operation in PLAN_OPERATIONS and not current:
        status = PLAN_OPERATIONS[operation]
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
    elif operation == "start" and not current:
        start(user, media, parent)
    elif operation == "resume" and not current:
        current = ViewingAttempt.objects.filter(user=user, item_id=media.pk).order_by("-ended_at", "-pk").first()
        if current and current.result == Result.CANCELLED:
            current.result = Result.ACTIVE
            current.ended_at = None
            current.save(update_fields=["result", "ended_at"])
            ViewingPlan.objects.filter(user=user, item_id=media.pk).delete()
    elif operation == "cancel" and (current or cancel_only(previous[media.pk])):
        current = attempt_for_cancellation(user, media, current, parent)
        cancelled_plan_items = [media.pk]
        if isinstance(media, TVShow):
            seasons = media.seasons.prefetch_related("provider_cards")
            season_attempts = {
                attempt.item_id: attempt
                for attempt in ViewingAttempt.objects.filter(item__season__show=media, user=user, result=Result.ACTIVE)
            }
            for season in seasons:
                status = viewing_state(user, season, summary=False)
                if cancel_only(status):
                    lineage.append(season)
                    previous[season.pk] = status
                    attempt_for_cancellation(user, season, season_attempts.get(season.pk), current)
                    cancelled_plan_items.append(season.pk)
        targets = Q(pk=current.pk)
        if is_container:
            targets |= viewing_descendants(media)
        cancelled = ViewingAttempt.objects.filter(targets, user=user, result=Result.ACTIVE)
        for attempt in cancelled.exclude(pk=current.pk).select_related("item"):
            child = getattr(attempt.item, attempt.item.kind)
            if child.pk not in previous:
                lineage.append(child)
                previous[child.pk] = viewing_state(user, child, summary=False)
            if isinstance(media, TVShow) and isinstance(child, Episode) and child.season_id not in previous:
                lineage.append(child.season)
                previous[child.season_id] = viewing_state(user, child.season, summary=False)
        ViewingPlan.objects.filter(user=user, item_id__in=cancelled_plan_items).delete()
        cancelled.update(result=Result.CANCELLED, ended_at=timezone.now())
        if not is_container:
            # Останавливаем локальный прогресс Jellyfin, не меняя завершённые просмотры.
            # Clear the local Jellyfin resume position while keeping completed viewings.
            JellyfinViewingSummary.objects.filter(
                user=user, item_id=media.pk, position_ticks__gt=0,
            ).update(position_ticks=0)
        if isinstance(media, Season) and cancel_only(previous[media.show_id]):
            siblings = media.show.seasons.exclude(pk=media.pk).prefetch_related("provider_cards")
            if not any(cancel_only(viewing_state(user, season, summary=False)) for season in siblings):
                show_attempt = attempt_for_cancellation(user, media.show, parent)
                ViewingPlan.objects.filter(user=user, item_id=media.show_id).delete()
                finish(show_attempt, Result.CANCELLED)
    elif operation == "complete" and not isinstance(media, (Season, TVShow)):
        current = current or start(user, media, parent)
        finish(current, Result.COMPLETE)
        parent = current.parent
        while parent and parent.result == Result.ACTIVE and parent.required_items:
            if progress(parent) != len(parent.required_items):
                break
            finish(parent, Result.COMPLETE)
            parent = parent.parent

    record_viewing_status_changes(user, lineage, previous)


def record_viewing_status_changes(user, media, previous):
    for item in media:
        status = viewing_state(user, item, summary=False)
        if status != previous[item.pk]:
            item.item.viewing_status_changes.create(user=user, previous=previous[item.pk], current=status)
