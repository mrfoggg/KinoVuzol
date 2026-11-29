from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from django.db import transaction
from django.utils.translation import gettext as _

from . import tmdb, tvdb
from .models import (
    EpisodeProviderMetadata, FilmographyCredit, FilmographyWork, MetadataProvider,
    MovieProviderMetadata, PersonProviderMetadata, TVShowProviderMetadata,
)


@dataclass(frozen=True)
class RemoteCredit:
    kind: str
    external_id: int
    title: str
    year: int | None
    character: str = ""
    job: str = ""
    department: str = ""
    artwork: str = ""
    release_date: date | None = None
    tmdb_vote_average: Decimal | None = None
    tmdb_vote_count: int | None = None


def clean_text(value, length=500):
    return value.strip()[:length] if isinstance(value, str) else ""


def parse_year(value):
    year = str(value).split("-", 1)[0]
    return int(year) if year.isascii() and year.isdecimal() and len(year) == 4 and year != "0000" else None


def parse_release_date(value):
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def filmography_votes(row):
    count = row.get("vote_count")
    if type(count) is not int or not 0 <= count < 2**31:
        count = None
    try:
        average = tmdb.vote_average(row, count)
        return (average.quantize(Decimal("0.01")) if average is not None else None), count
    except (InvalidOperation, ValueError):
        return None, None


def parse_tmdb(payload, person_id, *, original_fallback=True):
    if not isinstance(payload, dict) or payload.get("id") != person_id:
        raise tmdb.TMDBSearchError(_("Провайдер вернул некорректные данные фильмографии."))
    for section in ("cast", "crew"):
        rows = payload.get(section)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise tmdb.TMDBSearchError(_("Провайдер вернул некорректные данные фильмографии."))
        for row in rows:
            media_type = row.get("media_type")
            external_id = row.get("id")
            if media_type not in ("movie", "tv") or type(external_id) is not int or external_id <= 0:
                continue
            movie = media_type == "movie"
            raw_date = row.get("release_date" if movie else "first_air_date")
            poster_path = clean_text(row.get("poster_path"), 200)
            average, count = filmography_votes(row)
            yield RemoteCredit(
                FilmographyWork.Kind.MOVIE if movie else FilmographyWork.Kind.SHOW,
                external_id,
                clean_text(row.get("title" if movie else "name")) or (
                    clean_text(row.get("original_title" if movie else "original_name")) if original_fallback else ""
                ),
                parse_year(raw_date),
                release_date=parse_release_date(raw_date),
                tmdb_vote_average=average,
                tmdb_vote_count=count,
                character=clean_text(row.get("character")) if section == "cast" else "",
                job=clean_text(row.get("job")) if section == "crew" else "",
                department=clean_text(row.get("department"), 255) if section == "crew" else "",
                artwork=f"https://image.tmdb.org/t/p/w342{quote(poster_path)}" if poster_path.startswith("/") else "",
            )


def parse_tvdb(payload, person_id):
    rows = payload.get("characters") if isinstance(payload, dict) and payload.get("id") == person_id else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise tvdb.TVDBError(_("Провайдер вернул некорректные данные фильмографии."))
    for row in rows:
        if row.get("peopleId") not in (None, 0, person_id):
            continue
        role = clean_text(row.get("peopleType"))
        actor = role.casefold() in {"actor", "actress", "guest star", "guest actor", "voice actor"}
        # Запись с ID эпизода относится именно к этому эпизоду, даже если API также указывает сериал.
        # A credit with an episode ID belongs to that episode even if the API also includes the series.
        for field, kind in (
            ("episode", FilmographyWork.Kind.EPISODE),
            ("movie", FilmographyWork.Kind.MOVIE),
            ("series", FilmographyWork.Kind.SHOW),
        ):
            external_id = row.get(f"{field}Id")
            if type(external_id) is not int or external_id <= 0:
                continue
            work = row.get(field)
            if not isinstance(work, dict):
                work = {}
            if field == "movie":
                first_release = work.get("first_release")
                raw_date = first_release.get("date") if isinstance(first_release, dict) else None
            else:
                raw_date = work.get("firstAired" if field == "series" else "aired")
            release_date = parse_release_date(raw_date)
            yield RemoteCredit(
                kind, external_id, clean_text(work.get("name")),
                release_date.year if release_date else parse_year(work.get("year")),
                release_date=release_date,
                character=clean_text(row.get("name")) if actor else "", job="" if actor else role,
                artwork=tvdb.artwork_url(work.get("image")),
            )
            break


def load_person_filmography(card):
    if not card.external_id.isascii() or not card.external_id.isdecimal() or int(card.external_id) <= 0:
        raise ValueError(_("У карточки человека некорректный внешний ID."))
    person_id = int(card.external_id)
    english_titles = {}
    biographies = {}
    if card.provider == MetadataProvider.TMDB:
        payload = tmdb.get_person_filmography(person_id)
        credits = list(parse_tmdb(payload, person_id))
        english_titles = {
            (credit.kind, credit.external_id): credit.title
            for credit in parse_tmdb(payload, person_id, original_fallback=False)
            if credit.title
        }
    elif card.provider == MetadataProvider.TVDB:
        payload = tvdb.get_person_filmography(person_id)
        credits = list(parse_tvdb(payload, person_id))
        languages = {value: key for key, value in tvdb.LANGUAGE_CODES.items()}
        for entry in payload.get("biographies") or ():
            if isinstance(entry, dict) and (bio := clean_text(entry.get("biography"), 50000)):
                code = clean_text(entry.get("language"), 16)
                biographies[languages.get(code, code)] = bio
    else:
        raise ValueError(_("Провайдер не поддерживает загрузку фильмографии."))

    with transaction.atomic():
        current = PersonProviderMetadata.objects.select_for_update().filter(
            pk=card.pk, person_id=card.person_id, provider=card.provider, external_id=card.external_id,
        ).first()
        if current is None:
            raise ValueError(_("Привязка человека изменилась. Повторите загрузку."))
        if biographies:
            current.biographies = current.biographies | biographies
            current.save(update_fields=["biographies"])
        added = 0
        works = {}
        seen = set()
        # Общие работы блокируются в одном порядке при одновременной загрузке разных людей.
        # Shared works are locked in the same order when different people are imported concurrently.
        for credit in sorted(credits, key=lambda row: (row.kind, row.external_id)):
            key = (credit.kind, credit.external_id)
            if key not in works:
                works[key], _created = FilmographyWork.objects.select_for_update().get_or_create(
                    provider=current.provider, kind=credit.kind, external_id=str(credit.external_id),
                )
            work = works[key]
            changes = {}
            if credit.title and credit.title != work.title:
                changes["title"] = credit.title
            if key in english_titles and english_titles[key] != work.titles.get("en"):
                changes["titles"] = work.titles | {"en": english_titles[key]}
            if credit.artwork and credit.artwork != work.artwork:
                changes["artwork"] = credit.artwork
            if credit.release_date and credit.release_date != work.release_date:
                changes["release_date"] = credit.release_date
            if credit.year and credit.year != work.year and (credit.release_date or not work.release_date):
                changes["year"] = credit.year
            # Отсутствующий рейтинг не стирает ранее сохранённую оценку.
            # A missing rating does not erase a previously saved rating.
            if credit.tmdb_vote_average is not None or credit.tmdb_vote_count == 0:
                if credit.tmdb_vote_average != work.tmdb_vote_average:
                    changes["tmdb_vote_average"] = credit.tmdb_vote_average
                if credit.tmdb_vote_count != work.tmdb_vote_count:
                    changes["tmdb_vote_count"] = credit.tmdb_vote_count
            if changes:
                FilmographyWork.objects.filter(pk=work.pk).update(**changes)
                for field, value in changes.items():
                    setattr(work, field, value)
            role = (work.pk, credit.character, credit.job, credit.department)
            if role in seen:
                continue
            seen.add(role)
            _saved_credit, created = FilmographyCredit.objects.get_or_create(
                person_card=current, work=work, character=credit.character,
                job=credit.job, department=credit.department,
            )
            added += created
    return added, len(seen) - added


def load_tmdb_biography(card, language):
    person_id = int(card.external_id)
    biographies = {
        code: tmdb.get_person_biography(person_id, code)
        for code in dict.fromkeys((language, "en"))
    }
    with transaction.atomic():
        current = PersonProviderMetadata.objects.select_for_update().filter(
            pk=card.pk, person_id=card.person_id, provider=card.provider, external_id=card.external_id,
        ).first()
        if current is not None:
            current.biographies = current.biographies | biographies
            current.save(update_fields=["biographies"])


def save_work_titles(work_id, titles):
    if not titles:
        return
    with transaction.atomic():
        work = FilmographyWork.objects.select_for_update().filter(pk=work_id).first()
        if work is not None and work.titles != (updated := work.titles | titles):
            work.titles = updated
            work.save(update_fields=["titles"])


def load_tmdb_filmography_titles(person_card_id, language):
    card = PersonProviderMetadata.objects.filter(pk=person_card_id, provider=MetadataProvider.TMDB).first()
    if card is None:
        return
    work_ids = FilmographyCredit.objects.filter(person_card=card).values("work_id")
    works = {
        (kind, external_id): pk
        for pk, kind, external_id in FilmographyWork.objects.filter(
            provider=card.provider, pk__in=work_ids,
        ).values_list("pk", "kind", "external_id")
    }
    if not works:
        return

    person_id = int(card.external_id)
    payload = tmdb.get_person_filmography(person_id, language=language)
    # Один ответ TMDB содержит названия сразу для всех работ человека на выбранном языке.
    # One TMDB response contains titles for all of the person's works in the requested language.
    titles = {
        (credit.kind, str(credit.external_id)): credit.title
        for credit in parse_tmdb(payload, person_id, original_fallback=False)
        if credit.title
    }
    for key in works.keys() & titles.keys():
        save_work_titles(works[key], {language: titles[key]})


def load_tvdb_filmography_titles(person_card_id):
    sections = {
        FilmographyWork.Kind.MOVIE: "movies",
        FilmographyWork.Kind.SHOW: "series",
        FilmographyWork.Kind.EPISODE: "episodes",
    }
    work_ids = FilmographyCredit.objects.filter(person_card_id=person_card_id).values("work_id")
    works = FilmographyWork.objects.filter(provider=MetadataProvider.TVDB, pk__in=work_ids)
    targets = ((work.pk, sections[work.kind], int(work.external_id)) for work in works.iterator())
    for work_id, names in tvdb.iter_filmography_titles(targets):
        titles = {
            code: title
            for code, value in names.items()
            if (title := clean_text(value))
        }
        save_work_titles(work_id, titles)


FILMOGRAPHY_TARGETS = {
    FilmographyWork.Kind.MOVIE: (MovieProviderMetadata, "movie"),
    FilmographyWork.Kind.SHOW: (TVShowProviderMetadata, "show"),
    FilmographyWork.Kind.EPISODE: (EpisodeProviderMetadata, "episode"),
}


def local_filmography_media(credits):
    ids = defaultdict(set)
    for credit in credits:
        work = credit.work
        ids[work.provider, work.kind].add(work.external_id)

    # Вычисляем связь при показе, чтобы новая привязка медиа сразу появилась в фильмографии.
    # Resolve links on display so newly linked media appear immediately in the filmography.
    media = {}
    for (provider, kind), external_ids in ids.items():
        model, relation = FILMOGRAPHY_TARGETS[kind]
        cards = model.objects.filter(provider=provider, external_id__in=external_ids).select_related(relation)
        for card in cards:
            media[provider, kind, card.external_id] = getattr(card, relation)
    return media
