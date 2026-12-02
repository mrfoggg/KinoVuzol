from hashlib import sha256
from html import unescape
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core import signing
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from catalog.models import JellyfinCard, JellyfinWebhookConnection, MediaItem, SiteSettings
from catalog.provider_credentials import ProviderCredentialsError
from catalog.viewing import JELLYFIN_PLAYBACK_TIMEOUT, viewing_state
from integrations.jellyfin_import import JellyfinImportError, jellyfin_json, jellyfin_trickplay_tile
from integrations.jellyfin_viewing import item_uuid
from integrations.jellyfin_webhook import playback_number, playback_session_id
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

    external_id = UUID(state["item_id"])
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
        duration = (playback_number(row.get("RunTimeTicks")) if isinstance(row, dict) else None) or 0
        cache.set(key, duration, timeout=3600 if duration else 30)
    return duration


def trickplay_signer(user, settings):
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    return signing.Signer(salt=f"now-playing-trickplay:{user.pk}:{server}")


def trickplay_frame(state, settings, profile_id, user, position):
    item_id = UUID(state["item_id"])
    source_id = item_uuid(state.get("media_source_id")) or item_id
    server = sha256(settings.jellyfin_base_url.encode()).hexdigest()
    key = f"jellyfin:trickplay:{server}:{profile_id.hex}:{item_id.hex}"
    manifest = cache.get(key)
    if manifest is None:
        try:
            payload = jellyfin_json(settings, "Items", query={
                "Ids": item_id.hex, "UserId": profile_id.hex, "Fields": "Trickplay",
                "EnableImages": "false", "EnableUserData": "false",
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
        frames.append((width, height, index, x, y))
    if not frames:
        return None
    width, height, index, x, y = min(frames)
    token = trickplay_signer(user, settings).sign(f"{item_id.hex}:{source_id.hex}:{width}:{index}")
    return {
        "url": reverse("client_trickplay_tile", args=[token]),
        "width": width, "height": height, "x": x * width, "y": y * height,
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
        item, source, width, index = trickplay_signer(request.user, settings).unsign(token).split(":")
    except (signing.BadSignature, ValueError):
        return HttpResponse(status=404)
    snapshot = active_playback(request.user)
    if snapshot is None:
        return HttpResponse(status=404)
    state, _, _ = snapshot
    item_id = UUID(state["item_id"])
    source_id = item_uuid(state.get("media_source_id")) or item_id
    if (item, source) != (item_id.hex, source_id.hex):
        return HttpResponse(status=404)
    try:
        content = jellyfin_trickplay_tile(settings, item_id, source_id, int(width), int(index))
    except (JellyfinImportError, ProviderCredentialsError):
        return HttpResponse(status=404)
    response = HttpResponse(content, content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=120"
    response["Vary"] = "Cookie"
    return response


def change_playback(request, snapshot):
    command = {"pause": "Pause", "resume": "Unpause"}.get(request.POST.get("command"))
    if command is None:
        return HttpResponse(status=400)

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
        sessions = jellyfin_json(
            settings, "Sessions", query={"ControllableByUserId": profile_id.hex}, timeout=5,
        )
        if not isinstance(sessions, list):
            raise JellyfinImportError
        expected_session = playback_session_id(state.get("session_id"))
        expected_device = state.get("device_id") if expected_session is None else None

        def matches_playback(session):
            if not isinstance(session, dict) or item_uuid(session.get("UserId")) != profile_id:
                return False
            item = session.get("NowPlayingItem")
            return (
                isinstance(item, dict) and item_uuid(item.get("Id")) == expected_item
                and (expected_session is None or session.get("Id") == expected_session)
                and (not expected_device or session.get("DeviceId") == expected_device)
            )

        matching = [
            session for session in sessions
            if matches_playback(session) and session.get("SupportsRemoteControl") is True
        ]
        session_id = playback_session_id(matching[0].get("Id")) if len(matching) == 1 else None
        if session_id is None:
            error = _("Не удалось однозначно определить управляемый сеанс Jellyfin.")
            if not matching:
                # Jellyfin исключает неуправляемые сеансы из списка целей для команд.
                # Jellyfin excludes uncontrollable sessions from the list of command targets.
                try:
                    all_sessions = jellyfin_json(settings, "Sessions", timeout=5)
                except (JellyfinImportError, ProviderCredentialsError):
                    all_sessions = None
                if isinstance(all_sessions, list):
                    playback_sessions = [session for session in all_sessions if matches_playback(session)]
                    if len(playback_sessions) == 1 and playback_sessions[0].get("SupportsRemoteControl") is False:
                        error = _("Текущий плеер Jellyfin не поддерживает удалённое управление.")
            return JsonResponse({"error": error}, status=409)
        session_state = matching[0].get("PlayState")
        paused = session_state.get("IsPaused") if isinstance(session_state, dict) else None
        if isinstance(paused, bool) and paused == (command == "Pause"):
            return HttpResponse(status=204)
        jellyfin_json(
            settings, f"Sessions/{session_id}/Playing/{command}",
            query={"controllingUserId": profile_id.hex}, timeout=5, method="POST",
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
    if detail_id and (snapshot is not None or JellyfinWebhookConnection.objects.filter(user=request.user).exists()):
        item = MediaItem.objects.filter(pk=detail_id).select_related(
            "movie", "episode__season", "season", "tv_show",
        ).first()
        if item is not None:
            viewing = viewing_state(request.user, getattr(item, item.kind))
            locked = detail_id == context.get("media_id") or viewing["live_playback"]
            context["detail_viewing"] = viewing
            context["viewing_locked"] = locked
    context["rating_prompt"] = pending_rating_prompt(request.user)
    response = render(request, "client/now_playing.html", context)
    if snapshot is not None:
        response["X-Playback-Age"] = age
    return response


def playback_context(state, profile_id, user, age):
    settings = SiteSettings.get_solo()
    title, image, url, media_id = playback_media(state, settings)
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
        "trickplay": trickplay_frame(state, settings, profile_id, user, frame_position),
        "media_id": media_id,
        "url": url,
        "position": playback_time(state["position"]),
        "position_seconds": state["position"] // 10_000_000,
        "duration_seconds": duration // 10_000_000,
        "duration": playback_time(duration) if duration else "",
    }
