import json
import re
from collections import Counter
from zipfile import BadZipFile, ZipFile

from django.db import transaction
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from django.utils.translation import gettext as _

from catalog.imdb_ids import normalize_imdb_id
from catalog.models import (
    Episode, MediaItem, MediaKind, MediaList, MediaListEntry, Movie, Season, SiteSettings, TraktCard,
    TVShow, UserRating, ViewingAttempt, ViewingPlan, ViewingStatus,
)
from integrations.jellyfin_import import matching_items


DOCUMENT = re.compile(
    r"watched-history-\d+|ratings-(?:movies|shows|seasons|episodes)|lists-(?:watchlist|favorites|lists|list-[\w-]+)"
)
TARGETS = {
    "movie": (Movie, MediaKind.MOVIE), "show": (TVShow, MediaKind.TV_SHOW),
    "episode": (Episode, MediaKind.EPISODE), "season": (Season, MediaKind.SEASON),
}


class TraktImportError(ValueError):
    pass


def read_export(upload):
    if upload.size > 20 * 1024**2:
        raise TraktImportError(_("Файл Trakt слишком большой."))
    try:
        if upload.name.lower().endswith(".json"):
            documents = {upload.name[:-5]: json.load(upload)}
        else:
            with ZipFile(upload) as archive:
                members = [entry for entry in archive.infolist()
                           if DOCUMENT.fullmatch(entry.filename.removesuffix(".json")) and entry.filename.endswith(".json")]
                if sum(entry.file_size for entry in members) > 40 * 1024**2:
                    raise TraktImportError(_("Файл Trakt слишком большой."))
                documents = {entry.filename[:-5]: json.loads(archive.read(entry)) for entry in members}
    except (BadZipFile, UnicodeError, ValueError, RuntimeError, NotImplementedError) as error:
        if isinstance(error, TraktImportError):
            raise
        raise TraktImportError(_("Не удалось прочитать экспорт Trakt.")) from error
    if not documents or any(not DOCUMENT.fullmatch(name) or not isinstance(rows, list)
                            or any(not isinstance(row, dict) for row in rows)
                            for name, rows in documents.items()):
        raise TraktImportError(_("Не удалось прочитать экспорт Trakt."))
    return documents


def positive(value):
    return type(value) is int and 0 < value < 2**63


def export_timestamp(value):
    try:
        timestamp = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return timestamp if timestamp is not None and is_aware(timestamp) else None


def resolve(kind, data, show_data=None):
    if kind not in TARGETS or not isinstance(data, dict) or not isinstance(data.get("ids"), dict):
        return None
    model, media_kind = TARGETS[kind]
    raw = data["ids"]
    trakt_id = raw.get("trakt")
    if not positive(trakt_id):
        return None
    ids = {key: str(raw[key]) for key in ("tmdb", "tvdb") if positive(raw.get(key))}
    if imdb := normalize_imdb_id(raw.get("imdb")):
        ids["imdb"] = imdb
    matches = matching_items(model, ids) if kind != "season" else set()
    linked = TraktCard.objects.filter(kind=media_kind, trakt_id=trakt_id).first()
    if linked:
        matches.add(linked.item_id)
    if len(matches) > 1:
        return None

    parent = {}
    if kind in {"episode", "season"}:
        number = data.get("number")
        season_number = data.get("season") if kind == "episode" else number
        if any(type(value) is not int or not 0 <= value < 2**31 for value in (number, season_number)):
            return None
        show_id = resolve("show", show_data)
        if not show_id:
            return None
        if kind == "episode":
            season = Season.objects.filter(show_id=show_id, number=season_number).first()
            if not season:
                season = Season.objects.create(
                    item=MediaItem.objects.create(kind=MediaKind.SEASON), show_id=show_id, number=season_number,
                )
            parent = {"season_id": season.pk, "number": number}
        else:
            parent = {"show_id": show_id, "number": number}
        matches.update(model.objects.filter(**parent).values_list("pk", flat=True))
        if len(matches) > 1 or (matches and not model.objects.filter(pk__in=matches, **parent).exists()):
            return None

    title = data.get("title")
    title = title.strip()[:500] if isinstance(title, str) else ""
    if not matches and not title and kind in {"show", "movie"}:
        return None
    item_id = next(iter(matches), None)
    if item_id and TraktCard.objects.filter(item_id=item_id).exclude(trakt_id=trakt_id).exists():
        return None
    if not item_id:
        item_id = model.objects.create(item=MediaItem.objects.create(kind=media_kind), **parent).pk
    year = data.get("year")
    TraktCard.objects.update_or_create(
        item_id=item_id, defaults={"kind": media_kind, "trakt_id": trakt_id, "title": title,
                                    "year": year if positive(year) and year <= 32767 else None,
                                    "provider_ids": (linked.provider_ids if linked else {}) | ids},
    )
    return item_id


@transaction.atomic
def import_export(user, documents, *, metadata_targets=None):
    # Используем ту же блокировку каталога, что и импорт Jellyfin.
    # Use the same catalog lock as the Jellyfin import.
    SiteSettings.objects.select_for_update().get(pk=SiteSettings.get_solo().pk)
    counts = Counter()
    linked_items = {}
    files = [name for name in documents if name.startswith("lists-list-")]
    lists = {}
    for info in documents.get("lists-lists", []):
        ids = info.get("ids")
        list_id = ids.get("trakt") if isinstance(ids, dict) else None
        name = info.get("name")
        if positive(list_id) and isinstance(name, str) and name.strip():
            media_list, _created = MediaList.objects.update_or_create(
                user=user, key=f"trakt:{list_id}", defaults={"name": name[:255], "description": str(info.get("description") or "")},
            )
            lists.update({file: media_list for file in files if file.startswith(f"lists-list-{list_id}-")})
            counts["lists"] += 1
    if documents.get("lists-favorites"):
        lists["lists-favorites"], _created = MediaList.objects.get_or_create(user=user, key="favorites")

    for name, rows in documents.items():
        if name == "lists-lists":
            continue
        for row in rows:
            kind = row.get("type")
            if not isinstance(kind, str) or kind not in TARGETS:
                counts["skipped"] += 1
                continue
            data = row.get(kind)
            ids = data.get("ids") if isinstance(data, dict) else None
            trakt_id = ids.get("trakt") if isinstance(ids, dict) else None
            if not positive(trakt_id):
                counts["skipped"] += 1
                continue
            history = name.startswith("watched-history-")
            rating = name.startswith("ratings-")
            watchlist = name == "lists-watchlist"
            if not (history or rating or watchlist or name in lists):
                counts["skipped"] += 1
                continue
            if history:
                history_id = row.get("id")
                watched_at = export_timestamp(row.get("watched_at"))
                if not positive(history_id) or watched_at is None:
                    counts["skipped"] += 1
                    continue
                imported_item = ViewingAttempt.objects.filter(
                    user=user, trakt_history_id=history_id,
                ).values_list("item_id", flat=True).first()
                if imported_item:
                    if metadata_targets is not None:
                        metadata_targets.setdefault(kind, set()).add(imported_item)
                    continue
            if rating and (type(row.get("rating")) is not int or not 1 <= row["rating"] <= 10):
                counts["skipped"] += 1
                continue
            key = (kind, trakt_id)
            if key not in linked_items:
                linked_items[key] = resolve(kind, data, row.get("show"))
            item_id = linked_items[key]
            if not item_id:
                counts["skipped"] += 1
                continue
            if metadata_targets is not None:
                metadata_targets.setdefault(kind, set()).add(item_id)
            if history:
                existing = ViewingAttempt.objects.filter(
                    user=user, item_id=item_id, ended_at=watched_at, result=ViewingAttempt.Result.COMPLETE,
                    trakt_history_id__isnull=True,
                ).first()
                if existing:
                    existing.trakt_history_id = history_id
                    existing.save(update_fields=["trakt_history_id"])
                else:
                    attempt = ViewingAttempt.objects.create(
                        user=user, item_id=item_id, ended_at=watched_at, result=ViewingAttempt.Result.COMPLETE,
                        trakt_history_id=history_id,
                    )
                    ViewingAttempt.objects.filter(pk=attempt.pk).update(started_at=watched_at)
                    counts["history"] += 1
            elif rating:
                _, created = UserRating.objects.get_or_create(user=user, item_id=item_id, defaults={"value": row["rating"]})
                counts["ratings"] += created
            elif watchlist:
                added_at = export_timestamp(row.get("listed_at"))
                plan, created = ViewingPlan.objects.get_or_create(
                    user=user, item_id=item_id,
                    defaults={"status": ViewingStatus.PLAN_WATCH, "added_at": added_at},
                )
                if not created and added_at is not None:
                    ViewingPlan.objects.filter(
                        pk=plan.pk, status=ViewingStatus.PLAN_WATCH, added_at__isnull=True,
                    ).update(added_at=added_at)
                counts["watchlist"] += created
            else:
                rank = row.get("rank")
                added_at = export_timestamp(row.get("listed_at"))
                defaults = {
                    "rank": rank if positive(rank) and rank < 2**31 else 0,
                    "notes": str(row.get("notes") or ""),
                }
                entry, created = MediaListEntry.objects.update_or_create(
                    media_list=lists[name], item_id=item_id,
                    defaults=defaults, create_defaults={**defaults, "added_at": added_at},
                )
                if not created and added_at is not None:
                    MediaListEntry.objects.filter(pk=entry.pk, added_at__isnull=True).update(added_at=added_at)
                counts["favorites" if name == "lists-favorites" else "entries"] += created
    return counts


def metadata_jobs(targets):
    # Обновление сериала уже загружает сезоны и эпизоды. Достаточно одной задачи на сериал у каждого провайдера.
    # Refreshing a series already loads seasons and episodes. One job per series per provider is enough.
    shows = set(targets.get("show", ()))
    shows.update(Season.objects.filter(pk__in=targets.get("season", ())).values_list("show_id", flat=True))
    shows.update(Episode.objects.filter(pk__in=targets.get("episode", ())).values_list("season__show_id", flat=True))
    return [(kind, str(item_id)) for kind, ids in (("movie", targets.get("movie", ())), ("show", shows))
            for item_id in sorted(ids)]
