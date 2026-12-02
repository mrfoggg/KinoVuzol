import json
import logging
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from catalog.imdb_ids import normalize_imdb_id
from catalog.models import Episode, IMDbCatalogCard, JellyfinCard, MediaItem, MediaKind, Movie, Season, SiteSettings, TVShow

from .models import validate_jellyfin_url


logger = logging.getLogger(__name__)


class JellyfinImportError(Exception):
    pass


class JellyfinAuthorizationError(JellyfinImportError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@sensitive_variables()
def jellyfin_json(settings, path, *, query=None, opener=None, timeout=20, method="GET"):
    return _jellyfin_request(settings, path, query=query, opener=opener, timeout=timeout, method=method)


def jellyfin_trickplay_tile(settings, item_id, source_id, width, index):
    return _jellyfin_request(
        settings, f"Videos/{item_id.hex}/Trickplay/{width}/{index}.jpg",
        query={"MediaSourceId": source_id.hex}, timeout=3, image=True,
    )


@sensitive_variables()
def _jellyfin_request(settings, path, *, query=None, opener=None, timeout=20, method="GET", image=False):
    base = settings.jellyfin_base_url
    key = settings.get_jellyfin_api_key()
    if not base or not key:
        raise JellyfinImportError(_("Сначала сохраните адрес и API-ключ Jellyfin."))
    try:
        validate_jellyfin_url(base)
    except ValidationError:
        raise JellyfinImportError(_("Неверный адрес сервера Jellyfin.")) from None
    url = f"{base.rstrip('/')}/{path}"
    if query:
        url += "?" + urlencode(query)
    authorization = f'MediaBrowser Token="{key}"'
    if method in {"POST", "DELETE"}:
        # Для команд от имени пользователя Jellyfin создаёт сеанс по данным клиента.
        # Jellyfin uses the client metadata to create a session for commands on behalf of a user.
        authorization += ', Client="JellyTrack", Device="JellyTrack", DeviceId="jellytrack", Version="1.0"'
    request = Request(url, method=method, headers={
        "Authorization": authorization, "Accept": "image/jpeg" if image else "application/json",
    })
    try:
        with (opener or build_opener(NoRedirect())).open(request, timeout=timeout) as response:
            if image:
                limit = 8 * 1024 * 1024
                content = response.read(limit + 1)
                if response.headers.get_content_type() != "image/jpeg" or len(content) > limit:
                    raise JellyfinImportError
                return content
            return None if response.status == 204 else json.load(response)
    except HTTPError as error:
        if error.code in (401, 403):
            raise JellyfinAuthorizationError(_("Jellyfin отклонил API-ключ. Проверьте его в настройках.")) from None
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin.")) from None
    except (HTTPException, OSError, ValueError):
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin.")) from None


def jellyfin_items(settings, *, parent_id=None, item_types=None, profile_id=None):
    opener = build_opener(NoRedirect())
    start = 0
    while True:
        params = {
            "Recursive": "true",
            "IncludeItemTypes": item_types or ("Season,Episode" if parent_id else "Movie,Series"),
            **({"ParentId": parent_id.hex} if parent_id else {}),
            "Fields": "ProviderIds,Overview,DateCreated", "StartIndex": start, "Limit": 100,
        }
        if profile_id:
            params.update(UserId=profile_id.hex, EnableUserData="true")
        payload = jellyfin_json(settings, "Items", query=params, opener=opener)
        items = payload.get("Items") if isinstance(payload, dict) else None
        total = payload.get("TotalRecordCount") if isinstance(payload, dict) else None
        if not isinstance(items, list) or type(total) is not int or total < 0:
            raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin."))
        yield from items
        start += len(items)
        if start >= total:
            return
        if not items:
            raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin."))


def jellyfin_library_item(settings, external_id):
    payload = jellyfin_json(settings, "Items", query={
        "Ids": external_id.hex, "Recursive": "true", "Fields": "ProviderIds,Overview,DateCreated",
    }, timeout=8)
    rows = payload.get("Items") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 1:
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin."))
    if not rows:
        return None
    row = rows[0]
    try:
        if not isinstance(row.get("Type"), str) or UUID(row["Id"]) != external_id:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise JellyfinImportError(_("Не удалось прочитать библиотеку Jellyfin.")) from None
    return row


def matching_items(model, ids):
    matches = set()
    for provider in ("tmdb", "tvdb"):
        if value := ids.get(provider):
            matches.update(model.objects.filter(
                provider_cards__provider=provider, provider_cards__external_id=value,
            ).values_list("pk", flat=True))
    if (imdb_id := normalize_imdb_id(ids.get("imdb"))) and model is not Season:
        matches.update(IMDbCatalogCard.objects.filter(
            imdb_id=imdb_id, item_id__in=model.objects.values("pk"),
        ).values_list("item_id", flat=True))
        matches.update(model.objects.filter(provider_cards__imdb_id=imdb_id).values_list("pk", flat=True))
    for provider, value in ids.items():
        if provider in {"imdb", "tmdb", "tvdb"}:
            matches.update(JellyfinCard.objects.filter(
                item_id__in=model.objects.values("pk"), **{f"provider_ids__{provider}": value},
            ).values_list("item_id", flat=True))
    for provider, value in ids.items():
        if provider in {"imdb", "tmdb", "tvdb"}:
            matches.update(model.objects.filter(
                **{f"item__trakt_card__provider_ids__{provider}": value},
            ).values_list("pk", flat=True))
    return matches


def provider_ids(row):
    raw_ids = row.get("ProviderIds")
    return {
        key.casefold(): value.strip()
        for key, value in raw_ids.items() if isinstance(value, str) and value.strip()
    } if isinstance(raw_ids, dict) else {}


@transaction.atomic
def save_jellyfin_item(row):
    if not isinstance(row, dict):
        return "skipped"
    row_type = row.get("Type")
    if row_type not in ("Movie", "Series"):
        return "skipped"
    kind = MediaKind.MOVIE if row_type == "Movie" else MediaKind.TV_SHOW
    title = row.get("Name")
    if not isinstance(title, str) or not title.strip():
        return "skipped"
    try:
        external_id = UUID(row.get("Id", ""))
    except (ValueError, AttributeError, TypeError):
        return "skipped"
    ids = provider_ids(row)
    model = Movie if kind == MediaKind.MOVIE else TVShow
    # Блокируем настройки только на время записи, чтобы параллельные импорты не создавали дубли.
    SiteSettings.objects.select_for_update().get(pk=SiteSettings.get_solo().pk)
    existing = JellyfinCard.objects.select_related("item").filter(pk=external_id).first()
    if existing and existing.item.kind != kind:
        return "skipped"
    matches = matching_items(model, ids)
    if len(matches) > 1 or (existing and matches and existing.item_id not in matches):
        logger.warning("Конфликт идентификаторов Jellyfin для %s", external_id)
        return "skipped"
    if existing:
        item_id = existing.item_id
    elif matches:
        item_id = matches.pop()
    else:
        item = MediaItem.objects.create(kind=kind)
        model.objects.create(item=item)
        item_id = item.pk
    save_card(external_id, item_id, row, ids)
    return ("updated" if existing else "added"), external_id


def save_card(external_id, item_id, row, ids):
    year = row.get("ProductionYear")
    overview = row.get("Overview")
    value = row.get("DateCreated")
    try:
        created_at = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        created_at = None
    # Сохраняем прежнюю дату, если Jellyfin не вернул корректное значение.
    # Preserve the previous date if Jellyfin did not return a valid value.
    source_date = (
        {"jellyfin_created_at": created_at}
        if created_at and created_at.year > 1 and created_at.utcoffset() is not None else {}
    )
    JellyfinCard.objects.update_or_create(external_id=external_id, defaults={
        "item_id": item_id, "title": row["Name"].strip(), "provider_ids": ids,
        "year": year if type(year) is int and 1 <= year <= 9999 else None,
        "overview": overview if isinstance(overview, str) else "",
        **source_date,
        **({"runtime_ticks": runtime} if (runtime := jellyfin_runtime_ticks(row)) else {}),
    })


def jellyfin_runtime_ticks(row):
    value = row.get("RunTimeTicks") if isinstance(row, dict) else None
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def import_jellyfin_library():
    counts = {"added": 0, "updated": 0, "skipped": 0}
    imported = []
    for row in jellyfin_items(SiteSettings.get_solo()):
        result = save_jellyfin_item(row)
        if result == "skipped":
            counts["skipped"] += 1
            continue
        status, external_id = result
        counts[status] += 1
        imported.append(str(external_id))
    logger.info("Импорт Jellyfin: %s", counts)
    return imported


@transaction.atomic
def link_jellyfin_children(card):
    linked = skipped = 0
    settings = SiteSettings.objects.select_for_update().get(pk=SiteSettings.get_solo().pk)
    rows = list(jellyfin_items(settings, parent_id=card.pk))
    active_ids = set()
    linked_ids = set()
    # Сначала привязываем сезоны. По их Jellyfin ID затем можно уточнить сезон эпизода.
    rows.sort(key=lambda row: not isinstance(row, dict) or row.get("Type") != "Season")
    for row in rows:
        try:
            active_id = UUID(row["Id"])
        except (KeyError, ValueError, TypeError, AttributeError):
            active_id = None
        if active_id is not None:
            active_ids.add(active_id)
        reason = link_jellyfin_child(card.item_id, row)
        if reason:
            skipped += 1
            logger.warning(
                "Jellyfin %s: пропуск записи %s (%s): %s",
                card.pk, row.get("Id") if isinstance(row, dict) else None,
                row.get("Type") if isinstance(row, dict) else None, reason,
            )
        else:
            linked += 1
            linked_ids.add(active_id)

    removed = remove_stale_jellyfin_links(settings, linked_ids, active_ids)
    logger.info(
        "Jellyfin %s: привязано сезонов и эпизодов %s, пропущено %s, удалено устаревших привязок %s",
        card.pk, linked, skipped, removed,
    )
    return skipped


def remove_stale_jellyfin_links(settings, linked_ids, active_ids):
    # Удаляем только подтверждённые устаревшие ID записей с актуальной привязкой.
    # Remove only confirmed stale IDs from entries with a current link.
    linked_items = JellyfinCard.objects.filter(pk__in=linked_ids).values("item_id")
    old_ids = JellyfinCard.objects.filter(item_id__in=linked_items).exclude(pk__in=active_ids)
    stale_ids = [
        old_id for old_id in old_ids.values_list("pk", flat=True)
        if jellyfin_library_item(settings, old_id) is None
    ]
    return JellyfinCard.objects.filter(pk__in=stale_ids).delete()[0]


@transaction.atomic
def link_jellyfin_child(show_id, row, *, create_missing=False):
    if not isinstance(row, dict) or row.get("Type") not in ("Season", "Episode"):
        return "тип записи не поддерживается"
    title = row.get("Name")
    if not isinstance(title, str) or not title.strip():
        return "название отсутствует"
    try:
        external_id = UUID(row.get("Id", ""))
    except (ValueError, AttributeError, TypeError):
        return "некорректный Jellyfin ID"

    SiteSettings.objects.select_for_update().get(pk=SiteSettings.get_solo().pk)
    ids = provider_ids(row)
    number = row.get("IndexNumber")
    season_number = row.get("ParentIndexNumber")
    parent_season = None
    if row["Type"] == "Season":
        scoped = Season.objects.filter(show_id=show_id)
        numbered = scoped.filter(number=number) if type(number) is int else scoped.none()
    else:
        scoped = Episode.objects.filter(season__show_id=show_id)
        numbered = scoped.none()
        if type(number) is int:
            try:
                season_id = UUID(row.get("SeasonId", ""))
            except (ValueError, AttributeError, TypeError):
                season_id = None
            parent = JellyfinCard.objects.filter(pk=season_id).first() if season_id else None
            if parent:
                parent_season = Season.objects.filter(pk=parent.item_id, show_id=show_id).first()
            elif type(season_number) is int:
                parent_season = Season.objects.filter(show_id=show_id, number=season_number).first()
            if parent_season:
                numbered = scoped.filter(season=parent_season, number=number)
            # Один файл может покрывать несколько эпизодов. По номеру такой файл не сопоставляем.
            if row.get("IndexNumberEnd") not in (None, number):
                numbered = scoped.none()
                parent_season = None

    # Проверяем внешние ID и за пределами сериала, чтобы конфликт
    # не превратился в ошибочную привязку по номеру.
    matches = matching_items(scoped.model, ids)
    existing = JellyfinCard.objects.filter(pk=external_id).first()
    if matches:
        if len(matches) != 1 or not scoped.filter(pk__in=matches).exists():
            return "внешние ID неоднозначны или ведут к другому сериалу"
        item_id = matches.pop()
    else:
        item_id = numbered.values_list("pk", flat=True).first()
        if item_id is None:
            if existing and create_missing and scoped.filter(pk=existing.item_id).exists():
                save_card(external_id, existing.item_id, row, ids)
                return None
            if not create_missing or existing or type(number) is not int or not 0 <= number <= 2**31 - 1:
                return "нет совпадения по ID или номеру сезона и эпизода"
            if row["Type"] == "Season":
                item = MediaItem.objects.create(kind=MediaKind.SEASON)
                Season.objects.create(item=item, show_id=show_id, number=number)
            elif parent_season:
                item = MediaItem.objects.create(kind=MediaKind.EPISODE)
                Episode.objects.create(item=item, season=parent_season, number=number)
            else:
                return "не удалось определить сезон или запись охватывает несколько эпизодов"
            save_card(external_id, item.pk, row, ids)
            return None
        candidate = numbered.get(pk=item_id)
        imdb_card = getattr(candidate.item, "imdb_card", None)
        if ids.get("imdb") and imdb_card and imdb_card.imdb_id != ids["imdb"]:
            return "IMDb ID отличается от локальной карточки IMDb"
        for source in candidate.provider_cards.all():
            if ids.get(source.provider) and ids[source.provider] != source.external_id:
                return "ID провайдера отличается от локальной карточки"
            if ids.get("imdb") and getattr(source, "imdb_id", "") not in ("", ids["imdb"]):
                return "IMDb ID отличается от карточки провайдера"

    if existing and existing.item_id != item_id:
        return "Jellyfin ID уже привязан к другой записи"
    save_card(external_id, item_id, row, ids)
    return None
