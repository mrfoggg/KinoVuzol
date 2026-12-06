import logging
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from catalog.models import (
    JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection, MediaKind, SiteSettings,
    ViewingAttempt, ViewingPlan, ViewingRatingPrompt, ViewingStatus,
)
from catalog.viewing import complete_jellyfin_attempt, record_viewing_status_changes, start_rewatch, viewing_state

from .jellyfin_import import JellyfinImportError, jellyfin_items, jellyfin_json, jellyfin_library_item, jellyfin_runtime_ticks, link_jellyfin_child, save_jellyfin_item


CONTENT_TYPES = {"Movie": MediaKind.MOVIE, "Episode": MediaKind.EPISODE}


def sync_jellyfin_played_status(settings, user, item_ids, *, watched_on=None):
    linked_profiles = set(JellyfinWebhookConnection.objects.filter(user=user).values_list("profile_id", flat=True))
    imported_profiles = {}
    for item_id, profile_id in JellyfinViewingSummary.objects.filter(
        user=user, item_id__in=item_ids,
    ).values_list("item_id", "profile_id"):
        imported_profiles.setdefault(item_id, set()).add(profile_id)

    cards = JellyfinCard.objects.filter(
        item_id__in=item_ids, item__kind__in=CONTENT_TYPES.values(),
    ).order_by("pk").values_list("item_id", "pk")
    for item_id, external_id in cards:
        for profile_id in sorted(linked_profiles | imported_profiles.get(item_id, set())):
            query = {"userId": profile_id.hex}
            if watched_on is not None:
                query["datePlayed"] = watched_on.isoformat()
            jellyfin_json(
                settings, f"UserPlayedItems/{external_id.hex}",
                query=query, method="POST" if watched_on is not None else "DELETE", timeout=5,
            )


def jellyfin_profiles(settings):
    rows = jellyfin_json(settings, "Users")
    if not isinstance(rows, list):
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin."))
    try:
        return [(str(UUID(row["Id"])), row["Name"]) for row in rows if row.get("Name")]
    except (KeyError, ValueError, AttributeError, TypeError):
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin.")) from None


def viewing_date(value):
    if isinstance(value, str):
        try:
            date = parse_datetime(value)
            if date and date.utcoffset() is not None:
                return date
        except ValueError:
            pass
    return None


def nonnegative_int(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else 0


def item_uuid(value):
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None


def get_parent(settings, profile_id, cache, external_id, kind):
    if external_id not in cache:
        row = (
            jellyfin_json(settings, f"Items/{external_id.hex}", query={"UserId": profile_id.hex})
            if profile_id is not None else jellyfin_library_item(settings, external_id)
        )
        if not isinstance(row, dict) or row.get("Type") != kind or item_uuid(row.get("Id")) != external_id:
            raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin."))
        cache[external_id] = row
    return cache[external_id]


@transaction.atomic
def attach_jellyfin_child(row, show_id, season_id, parents):
    if show_id in parents and save_jellyfin_item(parents[show_id]) == "skipped":
        return "конфликт привязки сериала"
    show = JellyfinCard.objects.filter(pk=show_id, item__kind=MediaKind.TV_SHOW).first()
    if show is None:
        return "сериал не найден"
    if season_id is not None and season_id in parents:
        reason = link_jellyfin_child(show.item_id, parents[season_id], create_missing=True)
        if reason:
            return reason
    return link_jellyfin_child(show.item_id, row, create_missing=True)


def attach_missing_viewing_item(settings, profile_id, row, parents):
    if row["Type"] == "Movie":
        return "конфликт привязки или неполная карточка фильма" if save_jellyfin_item(row) == "skipped" else None

    return attach_missing_jellyfin_child(settings, profile_id, row, parents)


def attach_missing_jellyfin_child(settings, profile_id, row, parents):
    show_id = item_uuid(row.get("SeriesId"))
    is_episode = row["Type"] == "Episode"
    season_id = item_uuid(row.get("SeasonId")) if is_episode else None
    if not show_id or (is_episode and not season_id):
        return "отсутствует Jellyfin ID сериала или сезона"
    parent_ids = (show_id, season_id) if season_id else (show_id,)
    linked = set(JellyfinCard.objects.filter(pk__in=parent_ids).values_list("pk", flat=True))
    if show_id not in linked:
        get_parent(settings, profile_id, parents, show_id, "Series")
    if season_id and season_id not in linked:
        season = get_parent(settings, profile_id, parents, season_id, "Season")
        if item_uuid(season.get("SeriesId")) != show_id:
            return "сезон принадлежит другому сериалу"

    return attach_jellyfin_child(row, show_id, season_id, {pk: parents[pk] for pk in parent_ids if pk not in linked})


def import_jellyfin_viewing(profile_id, user_id, types):
    profile_id = UUID(profile_id)
    selected = {kind: CONTENT_TYPES[kind] for kind in types}
    snapshots = {}
    settings = SiteSettings.get_solo()
    for row in jellyfin_items(settings, profile_id=profile_id, item_types=",".join(selected)):
        if not isinstance(row, dict) or row.get("Type") not in tuple(selected):
            continue
        data = row.get("UserData")
        if not isinstance(data, dict) or type(data.get("Played")) is not bool:
            continue
        try:
            external_id = UUID(row["Id"])
        except (KeyError, ValueError, AttributeError, TypeError):
            continue
        snapshots[external_id] = (row, data)

    return save_viewing_snapshots(settings, profile_id, user_id, selected, snapshots)


def save_viewing_snapshots(
    settings, profile_id, user_id, selected, snapshots, *,
    stop_data=None, source=JellyfinViewingSummary.LastPlayedSource.API_IMPORT,
):
    linked = set(JellyfinCard.objects.filter(pk__in=snapshots).values_list("pk", flat=True))
    parents = {}
    logger = logging.getLogger(__name__)
    for external_id, (row, data) in snapshots.items():
        # Создаём карточки только для записей, у которых есть следы просмотра.
        if external_id in linked or not (
            data["Played"] or nonnegative_int(data.get("PlayCount"), 2**31 - 1)
            or nonnegative_int(data.get("PlaybackPositionTicks"), 2**63 - 1)
            or viewing_date(data.get("LastPlayedDate"))
        ):
            continue
        reason = attach_missing_viewing_item(settings, profile_id, row, parents)
        if reason:
            logger.warning("Импорт просмотров Jellyfin: пропуск %s: %s", external_id, reason)

    # Записываем сводку только после чтения всех страниц Jellyfin.
    with transaction.atomic():
        # Используем ту же блокировку, что и ручные действия с просмотрами.
        user = get_user_model().objects.select_for_update().get(pk=user_id)
        summaries = {}
        items = {}
        stopped_item_id = None
        completed_item_id = None
        duration_updates = []
        cards = JellyfinCard.objects.filter(pk__in=snapshots).select_related(
            "item__movie", "item__episode__season__show",
        ).order_by("pk")
        for card in cards:
            row, data = snapshots[card.pk]
            if card.item.kind != selected[row["Type"]]:
                continue
            items[card.item_id] = card.item
            summary = summaries.setdefault(card.item_id, JellyfinViewingSummary(
                user_id=user_id, profile_id=profile_id, item_id=card.item_id,
            ))
            summary.played |= data["Played"]
            summary.play_count = max(summary.play_count, nonnegative_int(data.get("PlayCount"), 2**31 - 1))
            position = nonnegative_int(data.get("PlaybackPositionTicks"), 2**63 - 1)
            if position > summary.position_ticks:
                summary.position_ticks = position
                summary.position_source_id = card.pk
            if (duration := jellyfin_runtime_ticks(row)) and duration != card.runtime_ticks:
                card.runtime_ticks = duration
                duration_updates.append(card)
            date = viewing_date(data.get("LastPlayedDate"))
            if date and (summary.last_played_at is None or date > summary.last_played_at):
                summary.last_played_at = date
            if stop_data is not None and card.pk == stop_data[0]:
                stopped_item_id = card.item_id
        prior_summaries = {
            summary.item_id: summary for summary in JellyfinViewingSummary.objects.filter(
                user=user, profile_id=profile_id, item_id__in=summaries,
            )
        }
        protected_items = set(ViewingAttempt.objects.filter(
            user=user, item_id__in=summaries, result=ViewingAttempt.Result.ACTIVE, is_rewatch=True,
        ).values_list("item_id", flat=True))
        # Сводка Jellyfin может повторно прислать отменённый или вручную завершённый пересмотр.
        # Jellyfin may resend a rewatch that was undone or completed manually.
        protected_items.update(
            item_id for item_id, prior in prior_summaries.items()
            if prior.ignore_snapshot_through and (
                not summaries[item_id].last_played_at
                or summaries[item_id].last_played_at <= max(filter(None, (
                    prior.last_played_at, prior.ignore_snapshot_through,
                )))
            )
        )
        if stopped_item_id is not None:
            protected_items.add(stopped_item_id)
        for item_id in protected_items:
            # Остановка и фоновый импорт сохраняют позицию. Дату и счётчик меняет
            # только подтверждение завершения, поскольку Jellyfin обновляет их при запуске.
            # Stops and imports save the position. Only a confirmed completion changes
            # the date and count, because Jellyfin can update them at startup.
            summary = summaries[item_id]
            prior = prior_summaries.get(item_id)
            summary.played = prior.played if prior else False
            summary.play_count = prior.play_count if prior else 0
            summary.last_played_at = prior.last_played_at if prior else None
        if stopped_item_id is not None:
            summary = summaries[stopped_item_id]
            prior = prior_summaries.get(stopped_item_id)
            finished_at = stop_data[1]
            already_recorded = max(filter(None, (
                summary.last_played_at, prior.ignore_snapshot_through if prior else None,
            )), default=None)
            if finished_at and (already_recorded is None or finished_at > already_recorded):
                if prior and (prior.played or prior.play_count):
                    media = getattr(items[stopped_item_id], items[stopped_item_id].kind, None)
                    if media is not None:
                        start_rewatch(user, media, started_at=finished_at)
                    # Сводка хранит одну дату. Сохраняем прежний просмотр перед её обновлением.
                    # The summary holds one date. Preserve the previous viewing before replacing it.
                    if prior.last_played_at:
                        history = ViewingAttempt.objects.filter(
                            user=user, item_id=stopped_item_id, result=ViewingAttempt.Result.COMPLETE,
                        )
                        if not history.filter(ended_at=prior.last_played_at).exists():
                            entry = history.create(
                                user=user, item_id=stopped_item_id, result=ViewingAttempt.Result.COMPLETE,
                                ended_at=prior.last_played_at, is_rewatch=False,
                            )
                            history.filter(pk=entry.pk).update(started_at=prior.last_played_at)
                summary.play_count = max(summary.play_count, int(summary.played)) + 1
                summary.played = True
                summary.last_played_at = finished_at
                summary.position_ticks = 0
                summary.position_source_id = None
                completed_item_id = stopped_item_id
        for item_id, summary in summaries.items():
            prior = prior_summaries.get(item_id)
            # Источник относится к сохранённой дате, а не к последнему обновлению сводки.
            # The source belongs to the stored date, not the latest summary update.
            if summary.last_played_at is not None:
                summary.last_played_source = (
                    prior.last_played_source if prior and summary.last_played_at == prior.last_played_at else source
                )
        previously_watched = {
            item_id for item_id, prior in prior_summaries.items() if prior.played or prior.play_count
        }
        affected = {}
        for item_id, summary in summaries.items():
            if item_id != completed_item_id and (item_id in previously_watched) == bool(summary.played or summary.play_count):
                continue
            item = items[item_id]
            media = getattr(item, item.kind, None)
            if media is None:
                continue
            affected[item_id] = media
            if item.kind == MediaKind.EPISODE:
                affected[media.season_id] = media.season
                affected[media.season.show_id] = media.season.show
        previous = {
            pk: viewing_state(user, media, summary=False, include_rewatch=True)
            for pk, media in affected.items()
        }
        JellyfinCard.objects.bulk_update(duration_updates, ["runtime_ticks"], batch_size=500)
        JellyfinViewingSummary.objects.bulk_create(
            summaries.values(), update_conflicts=True, batch_size=500,
            unique_fields=["user", "item", "profile_id"],
            update_fields=[
                "played", "play_count", "last_played_at", "last_played_source", "position_ticks", "position_source_id",
            ],
        )
        if completed_item_id is not None:
            # Подтверждённое завершение Jellyfin также закрывает вручную начатую сессию.
            # A confirmed Jellyfin completion also closes a manually started attempt.
            media = affected.get(completed_item_id)
            if media is not None:
                completed = complete_jellyfin_attempt(user, media, finished_at, previous) or []
                parents = {}
                if items[completed_item_id].kind == MediaKind.EPISODE:
                    for field, parent in (("season", media.season), ("show", media.season.show)):
                        if parent.pk in completed or (
                            previous[parent.pk][0] != ViewingStatus.COMPLETE
                            and viewing_state(user, parent, summary=False) == ViewingStatus.COMPLETE
                        ):
                            parents[field] = parent
                ViewingRatingPrompt.objects.create(user=user, item_id=completed_item_id, **parents)
        completed_dates = {
            item_id: summary.last_played_at for item_id, summary in summaries.items()
            if summary.last_played_at and (summary.played or summary.play_count)
        }
        if completed_dates:
            satisfied_plans = [
                pk for pk, item_id, added_at in ViewingPlan.objects.filter(
                    user=user, item_id__in=completed_dates,
                    status__in=(ViewingStatus.PLAN_WATCH, ViewingStatus.PLAN_REWATCH),
                ).values_list("pk", "item_id", "added_at")
                if added_at and added_at <= completed_dates[item_id]
            ]
            ViewingPlan.objects.filter(pk__in=satisfied_plans).delete()
        record_viewing_status_changes(user, affected.values(), previous)
    return len(summaries)
