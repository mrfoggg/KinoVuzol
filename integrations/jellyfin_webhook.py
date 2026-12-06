import json
import logging
import re

from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.http import HttpResponse
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from catalog.models import (
    JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection, JellyfinWebhookLog,
    SiteSettings, ViewingAttempt,
)
from catalog.viewing import start_rewatch

from .jellyfin_import import JellyfinImportError, jellyfin_json
from .jellyfin_library_events import LIBRARY_EVENTS, LIBRARY_TYPES, sync_library_item
from .jellyfin_viewing import CONTENT_TYPES, item_uuid, save_viewing_snapshots, viewing_date


logger = logging.getLogger(__name__)
PLAYBACK_EVENTS = ("PlaybackStart", "PlaybackProgress", "PlaybackStop", "Play", "Pause", "Stop", "UserDataSaved")


@csrf_exempt
@require_POST
def jellyfin_webhook(request, token):
    received_at = timezone.now()
    settings_id = SiteSettings.singleton_instance_id
    logging_enabled = SiteSettings.objects.filter(pk=settings_id, jellyfin_webhook_logging=True).exists()
    log_fields = {} if logging_enabled else None
    status_code = 500
    try:
        response = handle_jellyfin_webhook(request, token, log_fields)
        status_code = response.status_code
        return response
    finally:
        if log_fields is not None:
            try:
                with transaction.atomic():
                    # Запрос, начатый до очистки, не должен снова появиться в журнале после неё.
                    # A request that started before a clear must not reappear in the log afterwards.
                    settings = SiteSettings.objects.select_for_update().only(
                        "jellyfin_webhook_logging", "jellyfin_webhook_log_cleared_at",
                    ).get(pk=settings_id)
                    cleared_at = settings.jellyfin_webhook_log_cleared_at
                    if settings.jellyfin_webhook_logging and (cleared_at is None or received_at > cleared_at):
                        JellyfinWebhookLog.objects.create(
                            received_at=received_at, status_code=status_code, **log_fields,
                        )
            except DatabaseError:
                logger.exception("Не удалось сохранить запись журнала вебхуков Jellyfin.")


def handle_jellyfin_webhook(request, token, log_fields):
    connection = JellyfinWebhookConnection.objects.filter(token=token, user__is_active=True).first()
    if connection is None:
        return HttpResponse(status=404)

    body = request.read(65537)
    if len(body) > 65536:
        return HttpResponse(status=413)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return HttpResponse(status=400)
    if not isinstance(payload, dict):
        return HttpResponse(status=400)

    event = payload.get("NotificationType", payload.get("Event"))
    if log_fields is not None:
        # Сохраняем только известные названия и корректные UUID, чтобы в журнал не попали секреты из запроса.
        # Store only known names and valid UUIDs so that request secrets stay out of the log.
        if isinstance(event, str) and (event in LIBRARY_EVENTS or event in PLAYBACK_EVENTS):
            log_fields["event"] = event
        item = payload.get("Item", {"Id": payload.get("ItemId"), "Type": payload.get("ItemType")})
        if isinstance(item, dict):
            kind = item.get("Type")
            if isinstance(kind, str) and kind in LIBRARY_TYPES:
                log_fields["item_type"] = kind
            log_fields["item_id"] = item_uuid(item.get("Id"))
    if isinstance(event, str) and event in LIBRARY_EVENTS:
        item = payload.get("Item", {"Id": payload.get("ItemId"), "Type": payload.get("ItemType")})
        if not isinstance(item, dict) or (item.get("Type") is not None and not isinstance(item["Type"], str)):
            return HttpResponse(status=400)
        kind = item.get("Type")
        if kind and kind not in LIBRARY_TYPES:
            return HttpResponse(status=204)
        external_id = item_uuid(item.get("Id"))
        if external_id is None:
            return HttpResponse(status=400)
        try:
            sync_library_item(event, external_id, kind)
        except JellyfinImportError:
            return HttpResponse(status=502)
        return HttpResponse(status=204)
    if event not in PLAYBACK_EVENTS:
        return HttpResponse(status=204)
    save_reason = payload.get("SaveReason") if event == "UserDataSaved" else None
    if event == "UserDataSaved" and save_reason not in ("TogglePlayed", "PlaybackFinished"):
        return HttpResponse(status=204)
    if payload.get("UserId") and item_uuid(payload["UserId"]) != connection.profile_id:
        return HttpResponse(status=204)

    item = payload.get("Item", {
        "Id": payload.get("ItemId"),
        "Type": payload.get("ItemType"),
        "Name": payload.get("Name"),
        "SeriesName": payload.get("SeriesName"),
        "IndexNumber": payload.get("EpisodeNumber"),
    })
    if not isinstance(item, dict) or not isinstance(item.get("Type"), str):
        return HttpResponse(status=400)
    kind = item["Type"]
    if kind not in CONTENT_TYPES:
        return HttpResponse(status=204)
    external_id = item_uuid(item.get("Id"))
    if external_id is None:
        return HttpResponse(status=400)

    if event != "UserDataSaved":
        update_playback(connection, external_id, kind, event, payload, item)
    try:
        if event in ("PlaybackStart", "Play"):
            # При старте создаём недостающую привязку, чтобы «Сейчас смотрите» вело на локальную карточку.
            # Create missing links on playback start so Now Playing opens the local item.
            if not JellyfinCard.objects.filter(pk=external_id).exists():
                sync_library_item("ItemAdded", external_id, kind)
            begin_playback_attempt(connection, external_id, viewing_date(payload.get("UtcTimestamp")))
        elif event in ("PlaybackStop", "Stop", "UserDataSaved"):
            # При автопереходе завершение может прийти отдельно от события остановки.
            # With autoplay, completion can arrive separately from the stop event.
            stop_payload = None if save_reason == "TogglePlayed" else payload
            refresh_viewing(connection, external_id, kind, stop_payload=stop_payload)
    except JellyfinImportError:
        return HttpResponse(status=502)
    return HttpResponse(status=204)


def playback_number(value):
    if type(value) is str and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def playback_text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def playback_session_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) else None


@transaction.atomic
def update_playback(connection, external_id, kind, event, payload, item):
    # Используем ту же блокировку, что и ручная смена статуса.
    # Use the same lock as manual viewing changes.
    get_user_model().objects.select_for_update().get(pk=connection.user_id)
    now = timezone.now()
    event_time = min(viewing_date(payload.get("UtcTimestamp")) or now, now)
    updates = JellyfinWebhookConnection.objects.filter(pk=connection.pk).filter(
        Q(playback_at__isnull=True) | Q(playback_at__lte=event_time),
    )
    session_id = playback_session_id(payload.get("SessionId")) or playback_session_id(payload.get("Id"))
    device_id = playback_text(payload.get("DeviceId"), 256)
    media_source_id = item_uuid(payload.get("MediaSourceId"))
    current = updates.values_list("playback", flat=True).first()
    if current is None:
        return
    same_item = current.get("item_id") == str(external_id)
    same_device = not device_id or not current.get("device_id") or device_id == current["device_id"]
    same_session = not session_id or not current.get("session_id") or session_id == current["session_id"]
    if event in ("PlaybackStop", "Stop"):
        # Остановка на другом устройстве не должна очистить активное воспроизведение.
        # A stop on another device must not clear the active playback.
        if same_item and same_device and same_session:
            updates.update(playback={}, playback_at=event_time)
        return

    if event not in ("PlaybackStart", "Play") and same_item and same_device and same_session:
        session_id = session_id or current.get("session_id")
        device_id = device_id or current.get("device_id", "")
        media_source_id = media_source_id or item_uuid(current.get("media_source_id"))

    is_paused = payload.get("IsPaused")
    duration = playback_number(payload.get("RunTimeTicks"))
    if duration is None and media_source_id in (None, external_id):
        duration = playback_number(item.get("RunTimeTicks"))
    updates.update(playback_at=event_time, playback={
        "item_id": str(external_id),
        "session_id": session_id,
        "device_id": device_id,
        "media_source_id": str(media_source_id) if media_source_id else None,
        "kind": kind,
        "title": playback_text(item.get("SeriesName"), 3600) or playback_text(item.get("Name"), 3600),
        "episode": playback_number(item.get("IndexNumber")) if kind == "Episode" else None,
        "position": playback_number(payload.get("PlaybackPositionTicks")) or 0,
        "duration": duration,
        "paused": event == "Pause" or is_paused is True or str(is_paused).lower() == "true",
    })


@transaction.atomic
def begin_playback_attempt(connection, external_id, started_at):
    user = get_user_model().objects.select_for_update().get(pk=connection.user_id)
    card = JellyfinCard.objects.filter(pk=external_id).select_related(
        "item__movie", "item__episode__season__show",
    ).first()
    if card:
        if started_at and JellyfinViewingSummary.objects.filter(
            user=user, profile_id=connection.profile_id, item_id=card.item_id,
            ignore_snapshot_through__gte=started_at,
        ).exists():
            return
        media = getattr(card.item, card.item.kind, None)
        if media is not None:
            start_rewatch(
                user, media, started_at=min(started_at, timezone.now()) if started_at else None,
                open_first_pass=True,
            )


@transaction.atomic
def refresh_viewing(connection, external_id, kind, *, stop_payload=None):
    # Блокируем обновления пользователя до запроса, чтобы два webhook не записали данные в обратном порядке.
    # Lock the user's updates before fetching so two webhooks cannot write snapshots out of order.
    get_user_model().objects.select_for_update().get(pk=connection.user_id)
    settings = SiteSettings.get_solo()
    profile_id = connection.profile_id
    item_id = JellyfinCard.objects.filter(pk=external_id).values_list("item_id", flat=True).first()
    external_ids = (
        JellyfinCard.objects.filter(item_id=item_id).order_by("pk").values_list("pk", flat=True)
        if item_id else [external_id]
    )

    # У одного фильма может быть несколько карточек Jellyfin, поэтому обновляем сводку по всем копиям.
    # One movie can have multiple Jellyfin cards, so refresh its summary using all linked copies.
    snapshots = {}
    for card_id in external_ids:
        row = jellyfin_json(settings, f"Items/{card_id.hex}", query={"UserId": profile_id.hex})
        if not isinstance(row, dict) or row.get("Type") != kind or item_uuid(row.get("Id")) != card_id:
            raise JellyfinImportError
        data = row.get("UserData")
        if not isinstance(data, dict) or type(data.get("Played")) is not bool:
            raise JellyfinImportError
        snapshots[card_id] = row, data
    stop_data = None
    if stop_payload is not None:
        data = snapshots.get(external_id, (None, {}))[1]
        attempts = ViewingAttempt.objects.filter(user_id=connection.user_id, item_id=item_id)
        previously_watched = (
            JellyfinViewingSummary.objects.filter(user_id=connection.user_id, item_id=item_id)
            .exclude(played=False, play_count=0).exists()
            or attempts.filter(result=ViewingAttempt.Result.COMPLETE).exists()
        )
        started_at = attempts.filter(result=ViewingAttempt.Result.ACTIVE).values_list("started_at", flat=True).first()
        stop_data = external_id, stop_finished_at(
            stop_payload, data, previously_watched=previously_watched, started_at=started_at,
        )
    save_viewing_snapshots(
        settings, profile_id, connection.user_id, CONTENT_TYPES, snapshots,
        stop_data=stop_data, source=JellyfinViewingSummary.LastPlayedSource.WEBHOOK,
    )


def stop_finished_at(payload, user_data, *, previously_watched=False, started_at=None):
    signal = str(payload.get("PlayedToCompletion", "")).strip().lower()
    last_played = viewing_date(user_data.get("LastPlayedDate"))
    event_at = viewing_date(payload.get("UtcTimestamp"))
    if started_at and event_at and event_at < started_at:
        return None
    if signal == "true":
        return last_played if last_played and (not started_at or last_played >= started_at) else event_at
    # При первом просмотре Played может подтвердить завершение. При пересмотре
    # этот флаг уже установлен, а LastPlayedDate может обновиться при запуске.
    # Played can confirm a first viewing. During a rewatch it is already set,
    # and LastPlayedDate may change when playback starts.
    if signal != "false" and not previously_watched and user_data.get("Played") is True:
        return last_played
    return None
