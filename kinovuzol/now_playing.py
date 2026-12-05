from hashlib import sha256
from html import unescape
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core import signing
from django.db.models import F, OuterRef, Subquery
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from catalog.models import (
    JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection, MediaItem, MediaKind, SiteSettings, ViewingStatus,
)
from catalog.provider_credentials import ProviderCredentialsError
from catalog.viewing import JELLYFIN_PLAYBACK_TIMEOUT, viewing_state
from integrations.jellyfin_import import JellyfinImportError, jellyfin_json, jellyfin_runtime_ticks, jellyfin_trickplay_tile
from integrations.jellyfin_viewing import item_uuid
from integrations.jellyfin_webhook import playback_number, playback_session_id, playback_text
from integrations.models import jellyfin_item_url

from .ratings import pending_rating_prompt
from .movie_detail import episode_still, gallery_values, prioritized_cards


def playback_time(ticks):
    hours, remainder = divmod(ticks // 10_000_000, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def playback_media(state, settings):
    external_id = state["item_id"]
    card = JellyfinCard.objects.filter(pk=external_id).select_related(
        "item__movie", "item__episode__season__show",
    ).first()
    if card is None:
        return "", "", jellyfin_item_url(settings.jellyfin_base_url, UUID(external_id)), None

    if state["kind"] == "Episode" and (episode := getattr(card.item, "episode", None)):
        cards = prioritized_cards(episode.provider_cards.all(), settings.tv_provider_priority)
        artwork = next((url for provider in cards if (url := episode_still(provider, "w300"))), "")
        if not artwork:
            cards = prioritized_cards(episode.season.show.provider_cards.all(), settings.tv_provider_priority)
            artwork = landscape_artwork(cards)
        return card.title, artwork, reverse("client_episode_detail", args=[episode.pk]), episode.pk

    movie = getattr(card.item, "movie", None)
    if movie:
        cards = prioritized_cards(movie.provider_cards.all(), settings.movie_provider_priority)
        return card.title, landscape_artwork(cards), reverse("client_movie_detail", args=[movie.pk]), movie.pk
    return card.title, "", jellyfin_item_url(settings.jellyfin_base_url, card.external_id), None


def landscape_artwork(cards):
    for provider in cards:
        images = gallery_values(provider.landscape_images, tmdb_size="w300", by_rating=True)
        if images:
            return images[0]["url"]
    return ""


def playback_duration(state, settings, profile_id):
    if state["duration"]:
        return state["duration"]

    external_id = item_uuid(state.get("media_source_id")) or UUID(state["item_id"])
    stored = JellyfinCard.objects.filter(pk=external_id).values_list("runtime_ticks", flat=True).first()
    if stored:
        return stored
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    key = f"jellyfin:runtime:{server}:{profile_id.hex}:{external_id.hex}"
    duration = cache.get(key)
    if duration is None:
        # Старые шаблоны могут не передавать длительность. Кэшируем ответ, чтобы не обращаться к Jellyfin при каждом опросе.
        # Older templates may omit the runtime. Cache the response so each sidebar poll does not query Jellyfin.
        try:
            row = jellyfin_json(settings, f"Items/{external_id.hex}", query={"UserId": profile_id.hex}, timeout=2)
        except (JellyfinImportError, ProviderCredentialsError):
            row = None
        duration = jellyfin_runtime_ticks(row) or 0
        if duration:
            JellyfinCard.objects.filter(pk=external_id, runtime_ticks__isnull=True).update(runtime_ticks=duration)
        cache.set(key, duration, timeout=3600 if duration else 30)
    return duration


def saved_playback(user, item, cards, viewing):
    active = viewing["active"]
    rewatching = active and active.is_rewatch
    complete = viewing["status_code"] == ViewingStatus.COMPLETE and not rewatching
    summaries = JellyfinViewingSummary.objects.filter(user=user, item=item, position_ticks__gt=0)
    if not rewatching:
        summaries = summaries.filter(played=False)
    summary = None if complete else summaries.order_by(
        F("last_played_at").desc(nulls_last=True), "-position_ticks", "pk",
    ).first()
    position = summary.position_ticks if summary else 0
    source_id = summary.position_source_id if position else None
    card = cards.get(source_id)
    if not position:
        card = next(iter(cards.values()))
    duration = card.runtime_ticks if card else None
    settings = SiteSettings.get_solo()
    profile = summary.profile_id if summary else None
    if not duration and (card or source_id is None):
        ids = [card.pk] if card else list(cards)
        if settings.jellyfin_base_url:
            rows = saved_playback_rows(settings, item.pk, ids, profile)
            if card is None:
                # У старой позиции может не быть версии файла. Сверяем её с данными того же профиля.
                # Legacy positions may lack a file version. Match them against the same profile's data.
                matches = [
                    pk for pk, row in rows.items()
                    if isinstance(data := row.get("UserData"), dict)
                    and playback_number(data.get("PlaybackPositionTicks")) == position
                ]
                if len(matches) == 1:
                    card = cards[matches[0]]
                    JellyfinViewingSummary.objects.filter(
                        pk=summary.pk, position_ticks=position, position_source_id__isnull=True,
                    ).update(position_source_id=card.pk)
            if card:
                duration = card.runtime_ticks or jellyfin_runtime_ticks(rows.get(card.pk))
    if duration:
        position = duration if complete else min(position, duration)
    scale = max(1, duration // 10_000_000) if duration else (1 if not position else 0)
    return {
        "id": item.pk,
        "position": playback_time(position),
        "position_seconds": scale if complete else position // 10_000_000,
        "duration": playback_time(duration) if duration else "",
        "duration_seconds": scale,
        "show_time": bool(position or duration),
        "label": viewing["rewatch_status"] if rewatching else (
            viewing["status"] if duration or not position else _("Просмотрено")
        ),
        "movie": item.kind == MediaKind.MOVIE,
        "trickplay": (
            trickplay_frame(settings, user, card.pk, card.pk, profile, position, linked=True)
            if duration and card and settings.jellyfin_base_url else None
        ),
    }


def saved_playback_rows(settings, item_id, ids, profile):
    query = {"Ids": ",".join(pk.hex for pk in ids), "EnableImages": "false", "Recursive": "true"}
    if profile:
        query.update(UserId=profile.hex, EnableUserData="true")
    else:
        query["EnableUserData"] = "false"
    key = sha256(f"{settings.jellyfin_base_url}:{profile}:{query['Ids']}".encode()).hexdigest()
    key = f"jellyfin:saved-runtime:{key}"
    rows = cache.get(key)
    if rows is not None:
        return rows
    try:
        payload = jellyfin_json(settings, "Items", query=query, timeout=2)
    except (JellyfinImportError, ProviderCredentialsError):
        payload = None
    items = payload.get("Items") if isinstance(payload, dict) else None
    rows = {
        pk: row for row in items
        if isinstance(row, dict) and (pk := item_uuid(row.get("Id"))) in ids
    } if isinstance(items, list) else {}
    for pk, row in rows.items():
        if duration := jellyfin_runtime_ticks(row):
            JellyfinCard.objects.filter(pk=pk, item_id=item_id, runtime_ticks__isnull=True).update(runtime_ticks=duration)
    cache.set(key, rows, timeout=300 if rows else 60)
    return rows


def trickplay_signer(user, settings):
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    return signing.Signer(salt=f"now-playing-trickplay:{user.pk}:{server}")


def trickplay_frame(settings, user, item_id, source_id, profile_id, position, *, linked=False):
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    key = f"jellyfin:trickplay:{server}:{profile_id}:{item_id.hex}"
    manifest = cache.get(key)
    if manifest is None:
        try:
            payload = jellyfin_json(settings, "Items", query={
                "Ids": item_id.hex, "Fields": "Trickplay", "Recursive": "true",
                "EnableImages": "false", "EnableUserData": "false",
                **({"UserId": profile_id.hex} if profile_id else {}),
            }, timeout=2)
        except (JellyfinImportError, ProviderCredentialsError):
            payload = None
        rows = payload.get("Items") if isinstance(payload, dict) else None
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        manifest = row.get("Trickplay") if isinstance(row, dict) else None
        manifest = manifest if isinstance(manifest, dict) else {}
        cache.set(key, manifest, timeout=300 if manifest else 30)
    resolutions = next((value for source, value in manifest.items() if item_uuid(source) == source_id), None)
    if not isinstance(resolutions, dict):
        return None

    # Выбираем самый маленький доступный лист кадров, чтобы экономить трафик при опросе.
    # Choose the smallest available sheet to keep polling traffic low.
    frames = []
    for info in resolutions.values():
        if not isinstance(info, dict):
            continue
        width, height, columns, rows, interval, count = (
            playback_number(info.get(field))
            for field in ("Width", "Height", "TileWidth", "TileHeight", "Interval", "ThumbnailCount")
        )
        if not all((width, height, columns, rows, interval, count)) or max(width, height) > 4096:
            continue
        frame = min(position // (interval * 10_000), count - 1)
        index, offset = divmod(frame, columns * rows)
        y, x = divmod(offset, columns)
        frames.append((width, height, index, x, y, columns, rows, interval, count))
    if not frames:
        return None
    width, height, index, x, y, columns, rows, interval, count = min(frames)
    last_index = (count - 1) // (columns * rows)
    scope = "linked" if linked else profile_id.hex
    token = trickplay_signer(user, settings).sign(f"{item_id.hex}:{source_id.hex}:{scope}:{width}:{last_index}")
    return {
        "url": reverse("client_trickplay_tile", args=[token], query={"index": index}),
        "width": width, "height": height, "x": x * width, "y": y * height,
        "columns": columns, "rows": rows, "interval": interval, "count": count,
    }


def active_playback(user):
    return JellyfinWebhookConnection.objects.filter(
        user=user, playback_at__gte=timezone.now() - JELLYFIN_PLAYBACK_TIMEOUT,
    ).exclude(playback={}).order_by("-playback_at", "-pk").values_list("playback", "playback_at", "profile_id").first()


@login_required(login_url="client_login")
@require_safe
def trickplay_tile(request, token):
    settings = SiteSettings.get_solo()
    try:
        item, source, scope, width, last_index = trickplay_signer(request.user, settings).unsign(token).split(":")
    except (signing.BadSignature, ValueError):
        return HttpResponse(status=404)
    index = playback_number(request.GET.get("index"))
    if index is None or index > int(last_index):
        return HttpResponse(status=404)
    item_id, source_id = UUID(item), UUID(source)
    if scope == "linked":
        if source_id != item_id or not JellyfinCard.objects.filter(
            pk=item_id, item__kind__in=(MediaKind.MOVIE, MediaKind.EPISODE),
        ).exists():
            return HttpResponse(status=404)
    else:
        snapshot = active_playback(request.user)
        if snapshot is None:
            return HttpResponse(status=404)
        state, _, profile_id = snapshot
        active_item = UUID(state["item_id"])
        active_source = item_uuid(state.get("media_source_id")) or active_item
        if (item_id, source_id, scope) != (active_item, active_source, profile_id.hex):
            return HttpResponse(status=404)
    try:
        content = jellyfin_trickplay_tile(settings, item_id, source_id, int(width), index)
    except (JellyfinImportError, ProviderCredentialsError):
        return HttpResponse(status=404)
    response = HttpResponse(content, content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=120"
    response["Vary"] = "Cookie"
    return response


SEEK_OFFSETS = {"back-15": -15, "back-5": -5, "forward-5": 5, "forward-15": 15}
PLAYBACK_COMMANDS = {
    "pause": "Pause", "resume": "Unpause", "previous": "PreviousTrack", "next": "NextTrack",
    "seek": "Seek",
    **dict.fromkeys(SEEK_OFFSETS, "Seek"),
}


def matching_playback_sessions(settings, state, profile_id, *, controllable=True, timeout=5):
    sessions = jellyfin_json(
        settings, "Sessions", query={"ControllableByUserId": profile_id.hex} if controllable else None,
        timeout=timeout,
    )
    if not isinstance(sessions, list):
        raise JellyfinImportError
    expected_item = item_uuid(state["item_id"])
    expected_session = playback_session_id(state.get("session_id"))
    expected_device = state.get("device_id") if expected_session is None else None
    matches = []
    for session in sessions:
        if not isinstance(session, dict) or item_uuid(session.get("UserId")) != profile_id:
            continue
        item = session.get("NowPlayingItem")
        if (
            isinstance(item, dict) and item_uuid(item.get("Id")) == expected_item
            and (expected_session is None or session.get("Id") == expected_session)
            and (not expected_device or session.get("DeviceId") == expected_device)
            and (not controllable or session.get("SupportsRemoteControl") is True)
        ):
            matches.append(session)
    return matches


def playback_queue_index(session):
    queue = session.get("NowPlayingQueue")
    if not isinstance(queue, list):
        return None, 0
    playlist_id = session.get("PlaylistItemId")
    item_id = item_uuid(session["NowPlayingItem"].get("Id"))
    matches = [
        index for index, entry in enumerate(queue) if isinstance(entry, dict) and (
            entry.get("PlaylistItemId") == playlist_id if playlist_id else item_uuid(entry.get("Id")) == item_id
        )
    ]
    return (matches[0] if len(matches) == 1 else None), len(queue)


def playback_actions(session, state):
    player = session.get("PlayState")
    player = player if isinstance(player, dict) else {}
    position = playback_number(player.get("PositionTicks"))
    duration = playback_number(session["NowPlayingItem"].get("RunTimeTicks")) or state["duration"]
    can_seek = player.get("CanSeek") is True
    index, count = playback_queue_index(session)
    # Некоторые плееры управляют очередью локально и не передают её Jellyfin.
    # Some players manage their queue locally and do not report it to Jellyfin.
    queue_unreported = count == 0
    return {
        "toggle": True,
        "previous": queue_unreported or (index is not None and index > 0),
        "next": queue_unreported or (index is not None and index + 1 < count),
        "seek": can_seek,
        "back": can_seek and position is not None and position > 0,
        "forward": can_seek and position is not None and (not duration or position < duration),
    }, position, duration


def playback_queue_rows(settings, session, profile_id):
    queue = session.get("NowPlayingQueue")
    if not isinstance(queue, list) or not queue:
        return []
    index, _ = playback_queue_index(session)
    ids = [item_uuid(entry.get("Id")) if isinstance(entry, dict) else None for entry in queue]
    titles = dict(JellyfinCard.objects.filter(pk__in={pk for pk in ids if pk}).values_list("pk", "title"))
    item = session["NowPlayingItem"]
    if isinstance(item.get("Name"), str) and item["Name"]:
        titles[item_uuid(item.get("Id"))] = item["Name"]
    missing = sorted({pk for pk in ids if pk and not titles.get(pk)})
    for start in range(0, len(missing), 50):
        batch = missing[start:start + 50]
        id_list = ",".join(pk.hex for pk in batch)
        key = sha256(f"{settings.jellyfin_base_url}:{profile_id}:{id_list}".encode()).hexdigest()
        key = f"jellyfin:queue-titles:{key}"
        names = cache.get(key)
        if names is None:
            try:
                payload = jellyfin_json(settings, "Items", query={
                    "Ids": id_list, "UserId": profile_id.hex, "Recursive": "true",
                    "EnableImages": "false", "EnableUserData": "false",
                }, timeout=2)
            except (JellyfinImportError, ProviderCredentialsError):
                cache.set(key, {}, timeout=30)
                break
            items = payload.get("Items") if isinstance(payload, dict) else None
            names = {
                pk: row["Name"] for row in items if isinstance(row, dict)
                and (pk := item_uuid(row.get("Id"))) in batch and isinstance(row.get("Name"), str)
            } if isinstance(items, list) else {}
            cache.set(key, names, timeout=300 if names else 30)
        titles.update(names)
    return [{"title": titles.get(pk), "current": row == index} for row, pk in enumerate(ids)]


def playback_media_streams(item, source_id):
    sources = item.get("MediaSources")
    if source_id and isinstance(sources, list):
        for source in sources:
            if isinstance(source, dict) and item_uuid(source.get("Id")) == source_id:
                streams = source.get("MediaStreams")
                if isinstance(streams, list) and streams:
                    return streams
    streams = item.get("MediaStreams")
    if source_id in (None, item_uuid(item.get("Id"))) and isinstance(streams, list):
        return streams
    return []


def playback_session_details(settings, session, state, profile_id):
    player = session.get("PlayState")
    player = player if isinstance(player, dict) else {}
    audio = playback_number(player.get("AudioStreamIndex"))
    subtitle = playback_number(player.get("SubtitleStreamIndex"))
    item = session["NowPlayingItem"]
    item_id = item_uuid(item.get("Id"))
    source_id = item_uuid(player.get("MediaSourceId")) or item_uuid(state.get("media_source_id"))
    streams = playback_media_streams(item, source_id)
    if not streams and item_id and (audio is not None or subtitle is not None):
        # Список дорожек меняется реже, чем выбор активной дорожки.
        # The stream list changes less often than the track selected by the player.
        identity = sha256(f"{settings.jellyfin_base_url}:{profile_id}:{item_id}:{source_id}".encode()).hexdigest()
        key = f"jellyfin:playback-streams:{identity}"
        streams = cache.get(key)
        if streams is None:
            try:
                payload = jellyfin_json(settings, "Items", query={
                    "Ids": item_id.hex, "UserId": profile_id.hex, "Recursive": "true",
                    "Fields": "MediaSources,MediaStreams", "EnableImages": "false", "EnableUserData": "false",
                }, timeout=2)
            except (JellyfinImportError, ProviderCredentialsError):
                payload = None
            rows = payload.get("Items") if isinstance(payload, dict) else None
            match = next((
                row for row in rows if isinstance(row, dict) and item_uuid(row.get("Id")) == item_id
            ), {}) if isinstance(rows, list) else {}
            streams = playback_media_streams(match, source_id)
            cache.set(key, streams, timeout=300 if streams else 30)
    titles = {
        (stream.get("Type"), playback_number(stream.get("Index"))): (
            playback_text(stream.get("DisplayTitle"), 200) or playback_text(stream.get("Title"), 200)
            or playback_text(stream.get("Language"), 32)
        )
        for stream in streams if isinstance(stream, dict) and stream.get("Type") in ("Audio", "Subtitle")
    }
    return {
        "device": playback_text(session.get("DeviceName"), 200),
        "client": playback_text(session.get("Client"), 120),
        "version": playback_text(session.get("ApplicationVersion"), 80),
        "method": playback_text(player.get("PlayMethod"), 32),
        "audio_index": audio,
        "audio": titles.get(("Audio", audio)),
        "subtitle_index": subtitle,
        "subtitle": titles.get(("Subtitle", subtitle)),
        "subtitles_off": player.get("SubtitleStreamIndex") == -1,
    }


def detail_playback_controls(settings, state, profile_id):
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    identity = sha256(repr((state["item_id"], state.get("session_id"), state.get("device_id"))).encode()).hexdigest()
    key = f"jellyfin:playback-details:{server}:{profile_id.hex}:{identity}"
    controls = cache.get(key)
    if controls is None:
        # Короткий кэш позволяет опрашивать интерфейс каждую секунду без такого же потока запросов к Jellyfin.
        # A short cache keeps one-second UI polling from generating the same request rate against Jellyfin.
        controls = {}
        try:
            matches = matching_playback_sessions(settings, state, profile_id, timeout=2)
            if len(matches) == 1 and playback_session_id(matches[0].get("Id")):
                controls["playback_actions"], _, _ = playback_actions(matches[0], state)
            if not matches:
                matches = matching_playback_sessions(settings, state, profile_id, controllable=False, timeout=2)
            if len(matches) == 1:
                controls["playback_session"] = playback_session_details(settings, matches[0], state, profile_id)
                if state["kind"] != "Episode":
                    controls["playback_queue"] = playback_queue_rows(settings, matches[0], profile_id)
        except (JellyfinImportError, ProviderCredentialsError):
            pass
        cache.set(key, controls, timeout=5)
    return controls


def season_playback_rows(episode):
    title = JellyfinCard.objects.filter(item_id=OuterRef("pk")).order_by("pk").values("title")[:1]
    episodes = episode.season.episodes.order_by("number").annotate(queue_title=Subquery(title))
    return [
        {"number": number, "title": name, "current": pk == episode.pk}
        for pk, number, name in episodes.values_list("pk", "number", "queue_title")
    ]


def change_playback(request, snapshot):
    action = request.POST.get("command")
    command = PLAYBACK_COMMANDS.get(action)
    if command is None:
        return HttpResponse(status=400)
    target = None
    if action == "seek":
        seconds = playback_number(request.POST.get("position_seconds"))
        if seconds is None or seconds > (2**63 - 1) // 10_000_000:
            return HttpResponse(status=400)
        target = seconds * 10_000_000

    expected_item = item_uuid(request.POST.get("item_id"))
    expected_profile = item_uuid(request.POST.get("profile_id"))
    if snapshot is None or expected_item is None or expected_profile is None:
        return JsonResponse({"error": _("Сеанс воспроизведения изменился.")}, status=409)
    state, _playback_at, profile_id = snapshot
    if expected_profile != profile_id or expected_item != item_uuid(state.get("item_id")) or any(
        field in request.POST and request.POST[field] != (state.get(field) or "")
        for field in ("session_id", "device_id")
    ):
        return JsonResponse({"error": _("Сеанс воспроизведения изменился.")}, status=409)

    settings = SiteSettings.get_solo()
    try:
        matching = matching_playback_sessions(settings, state, profile_id)
        session_id = playback_session_id(matching[0].get("Id")) if len(matching) == 1 else None
        if session_id is None:
            error = _("Не удалось однозначно определить управляемый сеанс Jellyfin.")
            if not matching:
                # Jellyfin исключает неуправляемые сеансы из списка целей для команд.
                # Jellyfin excludes uncontrollable sessions from the list of command targets.
                try:
                    playback_sessions = matching_playback_sessions(settings, state, profile_id, controllable=False)
                except (JellyfinImportError, ProviderCredentialsError):
                    playback_sessions = []
                if len(playback_sessions) == 1 and playback_sessions[0].get("SupportsRemoteControl") is False:
                    error = _("Текущий плеер Jellyfin не поддерживает удалённое управление.")
            return JsonResponse({"error": error}, status=409)
        session_state = matching[0].get("PlayState")
        paused = session_state.get("IsPaused") if isinstance(session_state, dict) else None
        if command in ("Pause", "Unpause") and isinstance(paused, bool) and paused == (command == "Pause"):
            return HttpResponse(status=204)
        query = {"controllingUserId": profile_id.hex}
        if command == "Seek" or action in ("previous", "next"):
            actions, position, duration = playback_actions(matching[0], state)
            offset = SEEK_OFFSETS.get(action)
            availability = action if offset is None else "back" if offset < 0 else "forward"
            if not actions[availability]:
                return JsonResponse({"error": _("Эта команда сейчас недоступна.")}, status=409)
            if offset is not None:
                target = max(0, position + offset * 10_000_000)
            if target is not None:
                query["seekPositionTicks"] = min(target, duration or 2**63 - 1)
        jellyfin_json(
            settings, f"Sessions/{session_id}/Playing/{command}",
            query=query, timeout=5, method="POST",
        )
    except (JellyfinImportError, ProviderCredentialsError):
        return JsonResponse({"error": _("Не удалось отправить команду в Jellyfin.")}, status=502)
    return HttpResponse(status=204)


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def now_playing(request):
    detail_id = item_uuid(request.GET.get("media"))
    snapshot = active_playback(request.user)
    if request.method == "POST":
        return change_playback(request, snapshot)
    context = {}
    if snapshot is not None:
        state, playback_at, profile_id = snapshot
        # Возраст позиции считаем по часам сервера, независимо от часов браузера.
        # Use the server clock so the browser clock does not affect playback position.
        age = max(0, int((timezone.now() - playback_at).total_seconds()))
        context = playback_context(state, profile_id, request.user, age)
        if detail_id and detail_id == context.get("media_id") and context["playback_control_enabled"]:
            context.update(detail_playback_controls(SiteSettings.get_solo(), state, profile_id))
    if detail_id:
        item = MediaItem.objects.filter(pk=detail_id).select_related(
            "movie", "episode__season", "season", "tv_show",
        ).first()
        if item is not None:
            live = detail_id == context.get("media_id")
            if live and item.kind == MediaKind.EPISODE:
                context["playback_queue"] = season_playback_rows(item.episode)
                context["playback_queue_is_season"] = True
            cards = (
                {card.pk: card for card in item.jellyfin_cards.order_by("pk")}
                if not live and item.kind in (MediaKind.MOVIE, MediaKind.EPISODE) else {}
            )
            if cards or snapshot is not None or JellyfinWebhookConnection.objects.filter(user=request.user).exists():
                viewing = viewing_state(request.user, getattr(item, item.kind))
                context["detail_viewing"] = viewing
                context["viewing_locked"] = live or viewing["live_playback"]
                if cards:
                    context["saved_playback"] = saved_playback(request.user, item, cards, viewing)
    context["rating_prompt"] = pending_rating_prompt(request.user)
    response = render(request, "client/now_playing.html", context)
    if snapshot is not None:
        response["X-Playback-Age"] = age
        response["X-Playback-At"] = playback_at.isoformat()
    return response


def playback_context(state, profile_id, user, age):
    settings = SiteSettings.get_solo()
    title, image, url, media_id = playback_media(state, settings)
    item_id = UUID(state["item_id"])
    source_id = item_uuid(state.get("media_source_id")) or item_id
    duration = playback_duration(state, settings, profile_id)
    frame_position = state["position"] + (0 if state["paused"] else age * 10_000_000)
    if duration:
        frame_position = min(frame_position, duration)
    # Handlebars может передать название с HTML-сущностями. Декодируем их перед выводом,
    # а шаблон экранирует полученный текст при вставке в HTML.
    # Handlebars may send HTML entities in the title. Decode them before rendering,
    # then let the template escape the resulting text for HTML.
    display_title = unescape(state["title"])[:300].strip() or title
    return {
        "playback": state,
        "playback_profile_id": profile_id,
        "playback_control_enabled": bool(settings.jellyfin_base_url),
        "title": display_title,
        "image": image,
        "trickplay": trickplay_frame(settings, user, item_id, source_id, profile_id, frame_position),
        "media_id": media_id,
        "url": url,
        "position": playback_time(state["position"]),
        "position_seconds": state["position"] // 10_000_000,
        "duration_seconds": duration // 10_000_000,
        "duration": playback_time(duration) if duration else "",
    }
