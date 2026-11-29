import json
import sqlite3
from contextlib import closing

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Episode, IMDbCatalogCard, IMDbRating, MediaItem, MediaKind, Movie, Person, Season, TVShow


INDEX_PATH = settings.BASE_DIR.parent / ".imdb-search.sqlite3"

TITLE_TYPES = {
    "movie": ("movie", "tvMovie", "short", "video", "tvSpecial", "tvShort"),
    "tvshow": ("tvSeries", "tvMiniSeries"),
    "episode": ("tvEpisode",),
    "person": ("person",),
}


def search_imdb(model, *, imdb_id="", query="", year=None, offset=0, include_details=False):
    if not imdb_id and model not in {"movie", "tvshow"}:
        return []
    folded_query = query.casefold()
    placeholders = ", ".join("?" for kind in TITLE_TYPES[model])
    sql = f"""SELECT entry.*,
        (SELECT parent.name FROM entry AS parent WHERE parent.id = entry.parent) AS parent_name
        FROM entry WHERE kind IN ({placeholders})"""
    params = list(TITLE_TYPES[model])
    if imdb_id:
        sql += " AND id = ?"
        params.append(imdb_id)
    if year is not None:
        sql += " AND year = ?"
        params.append(year)

    ordering = "entry.id"
    with closing(sqlite3.connect(f"{INDEX_PATH.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not imdb_id:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('title_trigram', 'entry_trigram')"
            )}
            use_trigrams = len(folded_query) >= 3 and "\x00" not in folded_query
            # Кавычки превращают ввод в буквальную фразу для синтаксиса FTS5.
            phrase = '"' + folded_query.replace('"', '""') + '"'
            if "title_trigram" in tables:
                candidates = "search_title"
                condition = "instr(search_title.title, ?) > 0"
                query_arg = folded_query
                if use_trigrams:
                    candidates += " JOIN title_trigram ON title_trigram.rowid = search_title.rowid"
                    condition = "title_trigram MATCH ?"
                    query_arg = phrase
                matches = f"""WITH matches AS (
                    SELECT entry_id, MAX(search_title.title = ?) AS exact
                    FROM {candidates} WHERE {condition} GROUP BY entry_id
                ) """
                sql = matches + sql.replace("FROM entry WHERE", "FROM matches JOIN entry ON entry.id = matches.entry_id WHERE")
                params = [folded_query, query_arg, *params]
                ordering = "matches.exact DESC, entry.name COLLATE NOCASE, entry.id"
            else:
                # Старый файл остаётся доступен, пока собирается новый.
                if use_trigrams and "entry_trigram" in tables:
                    sql += " AND entry.rowid IN (SELECT rowid FROM entry_trigram WHERE entry_trigram MATCH ?)"
                    params.append(phrase)
                else:
                    sql += " AND (instr(search_name, ?) > 0 OR instr(search_original, ?) > 0)"
                    params.extend((folded_query, folded_query))
                ordering = "CASE WHEN search_name = ? OR search_original = ? THEN 0 ELSE 1 END, search_name, id"
                params.extend((folded_query, folded_query))
        rows = db.execute(sql + f" ORDER BY {ordering} LIMIT 51 OFFSET ?", (*params, offset)).fetchall()
        if include_details:
            return [dict(row, metadata=entry_metadata(db, row)) for row in rows]
        return rows


def entry_metadata(db, row):
    if "details" not in row.keys():
        raise sqlite3.OperationalError("IMDb index schema is out of date")
    keys = ("birthYear", "deathYear", "primaryProfession", "knownForTitles") if row["kind"] == "person" else (
        "isAdult", "endYear", "runtimeMinutes", "genres",
    )
    metadata = dict(zip(keys, json.loads(row["details"]), strict=True))
    metadata["type"] = row["kind"]
    if row["kind"] != "person":
        metadata.update(originalTitle=row["original"], parentTconst=row["parent"], seasonNumber=row["season"], episodeNumber=row["number"])
        metadata["alternateTitles"] = [
            dict(alias) for alias in db.execute("""SELECT ordering, title, region, language, types, attributes,
                original AS isOriginalTitle FROM title_alias WHERE entry_id = ? ORDER BY ordering""", (row["id"],))
        ]
    for key in ("primaryProfession", "knownForTitles", "genres"):
        if metadata.get(key) is not None:
            metadata[key] = metadata[key].split(",")
    for key in ("birthYear", "deathYear", "endYear", "runtimeMinutes", "isAdult"):
        if metadata.get(key) is not None:
            metadata[key] = int(metadata[key])
    return metadata


def cached_rating(imdb_id):
    from decimal import InvalidOperation

    from .management.commands.import_imdb_ratings import Command, RATINGS_PATH

    if not RATINGS_PATH.is_file():
        return None
    try:
        return Command.read_ratings(RATINGS_PATH, {imdb_id}, timezone.now()).get(imdb_id)
    except (OSError, EOFError, ValueError, TypeError, InvalidOperation):
        # Ошибка чтения кэша рейтингов не должна мешать созданию карточки.
        return None


def save_cached_rating(imdb_id, rating):
    if rating is not None:
        IMDbRating.objects.get_or_create(imdb_id=imdb_id, defaults={
            "average_rating": rating.average_rating, "vote_count": rating.vote_count,
            "imported_at": rating.imported_at,
        })


def fill_local_imdb_card(media, imdb_id, *, include_rating=True):
    if not imdb_id:
        return

    try:
        entries = search_imdb(media._meta.model_name, imdb_id=imdb_id, include_details=True)
    except (sqlite3.Error, ValueError):
        # Локальный индекс может отсутствовать или ещё не быть пересобран.
        entries = []
    if entries:
        entry = entries[0]
        # Если IMDb ID уже связан, сохраняем существующего владельца карточки.
        IMDbCatalogCard.objects.get_or_create(imdb_id=imdb_id, defaults={
            "item": media.item, "title": entry["name"], "year": entry["year"],
            "metadata": entry["metadata"],
        })
    if include_rating and not IMDbRating.objects.filter(pk=imdb_id).exists():
        save_cached_rating(imdb_id, cached_rating(imdb_id))


def existing_cards(model, ids):
    if not ids:
        return {}

    owner = "person" if model._meta.model_name == "person" else "item"
    linked = dict(IMDbCatalogCard.objects.filter(
        imdb_id__in=ids, **{f"{owner}_id__in": model.objects.values("pk")},
    ).values_list("imdb_id", f"{owner}_id"))
    for imdb_id, pk in model.objects.filter(provider_cards__imdb_id__in=ids).order_by("pk").values_list(
        "provider_cards__imdb_id", "pk",
    ):
        linked.setdefault(imdb_id, pk)
    return linked


class IMDbEpisodeLinkError(Exception):
    pass


def create_imdb_card(model, entry, *, can_add_season=False):
    imdb_id = entry["id"]
    existing = existing_cards(model, [imdb_id]).get(imdb_id)
    if existing:
        return existing
    rating = cached_rating(imdb_id) if model is not Person and not IMDbRating.objects.filter(pk=imdb_id).exists() else None
    try:
        with transaction.atomic():
            fields = {"imdb_id": imdb_id, "title": entry["name"], "year": entry["year"], "metadata": entry["metadata"]}
            if model is Person:
                obj = Person.objects.create(name=entry["name"][:255])
                fields["person"] = obj
            else:
                kind = {TVShow: MediaKind.TV_SHOW, Episode: MediaKind.EPISODE, Movie: MediaKind.MOVIE}[model]
                if model is Episode:
                    show_id = existing_cards(TVShow, [entry["parent"]]).get(entry["parent"])
                    if show_id is None:
                        raise IMDbEpisodeLinkError
                    show = TVShow.objects.select_for_update().get(pk=show_id)
                    season = Season.objects.filter(show=show, number=entry["season"]).first()
                    if season is None:
                        if not can_add_season:
                            raise PermissionDenied
                        season = Season.objects.create(
                            show=show, number=entry["season"], item=MediaItem.objects.create(kind=MediaKind.SEASON),
                        )
                    season = Season.objects.select_for_update().get(pk=season.pk)
                    episode = Episode.objects.filter(season=season, number=entry["number"]).first()
                    if episode:
                        if existing := existing_cards(model, [imdb_id]).get(imdb_id):
                            return existing
                        # Существующий эпизод связываем только по подтверждённому IMDb ID.
                        raise IMDbEpisodeLinkError
                    item = MediaItem.objects.create(kind=kind)
                    obj = Episode.objects.create(item=item, season=season, number=entry["number"])
                else:
                    item = MediaItem.objects.create(kind=kind)
                    obj = model.objects.create(item=item)
                fields["item"] = item
            IMDbCatalogCard.objects.create(**fields)
            save_cached_rating(imdb_id, rating)
            return obj.pk
    except IntegrityError:
        existing = existing_cards(model, [imdb_id]).get(imdb_id)
        if existing:
            return existing
        raise
