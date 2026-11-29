from urllib.parse import quote

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.translation import gettext as _

from . import tmdb, tvdb
from .filmography import clean_text, filmography_votes, parse_release_date, parse_year
from .models import CompanyProviderMetadata, FilmographyWork, MetadataProvider


def company_website(value):
    value = clean_text(value)
    try:
        URLValidator(schemes=["http", "https"])(value)
    except ValidationError:
        return ""
    return value


def company_profile(payload, provider):
    if provider == MetadataProvider.TMDB:
        parent = payload.get("parent_company")
        return {
            "description": clean_text(payload.get("description"), 10000),
            "country": clean_text(payload.get("origin_country"), 20),
            "headquarters": clean_text(payload.get("headquarters")),
            "website": company_website(payload.get("homepage")),
            "parent": clean_text(parent.get("name")) if isinstance(parent, dict) else "",
        }
    parent = payload.get("parentCompany")
    company_type = payload.get("companyType")
    aliases = payload.get("aliases")
    return {
        "country": clean_text(payload.get("country"), 20),
        "company_type": clean_text(company_type.get("companyTypeName")) if isinstance(company_type, dict) else "",
        "parent": clean_text(parent.get("name")) if isinstance(parent, dict) else "",
        "active_from": clean_text(payload.get("activeDate"), 30),
        "active_to": clean_text(payload.get("inactiveDate"), 30),
        "aliases": list(dict.fromkeys(
            clean_text(alias.get("name")) for alias in aliases if isinstance(alias, dict) and clean_text(alias.get("name"))
        )) if isinstance(aliases, list) else [],
    }


def company_work(row, kind, provider, language):
    movie = kind == FilmographyWork.Kind.MOVIE
    rating = None
    if provider == MetadataProvider.TMDB:
        external_id = row.get("id")
        title = clean_text(row.get("title" if movie else "name")) or clean_text(
            row.get("original_title" if movie else "original_name")
        )
        date = row.get("release_date" if movie else "first_air_date")
        path = clean_text(row.get("poster_path"), 200)
        poster = f"https://image.tmdb.org/t/p/w342{quote(path)}" if path.startswith("/") else ""
        rating, _count = filmography_votes(row)
    else:
        value = str(row.get("tvdb_id", ""))
        external_id = int(value) if value.isascii() and value.isdecimal() and len(value) <= 10 else None
        translations = row.get("translations")
        title = clean_text(translations.get(tvdb.LANGUAGE_CODES[language])) if isinstance(translations, dict) else ""
        title = title or clean_text(row.get("name"))
        date = row.get("first_air_time") or row.get("year")
        poster = tvdb.artwork_url(row.get("image_url"))
    if type(external_id) is not int or not 1 <= external_id <= 2147483647 or not title:
        return None
    release_date = parse_release_date(date)
    return {
        "kind": kind, "id": str(external_id), "title": title, "year": parse_year(date),
        "release_date": release_date.isoformat() if release_date else "",
        "poster": poster,
        "rating": str(rating) if rating is not None else None,
    }


def refresh_company_provider(card, language):
    external_id = card.external_id
    if not external_id.isascii() or not external_id.isdecimal() or len(external_id) > 10 or not 1 <= int(external_id) <= 2147483647:
        raise ValueError(_("У карточки компании некорректный внешний ID."))
    external_id = int(external_id)
    if card.provider == MetadataProvider.TMDB:
        if card.namespace not in {"company", "network"}:
            raise ValueError(_("У карточки компании некорректный внешний ID."))
        payload = tmdb.get_company_details(card.namespace, external_id)
        if not isinstance(payload, dict) or payload.get("id") != external_id:
            raise tmdb.TMDBSearchError(_("Провайдер вернул некорректные данные компании."))
        types = ("movie", "tv") if card.namespace == "company" else ("tv",)
        groups = {
            media_type: tmdb.discover_company_works(card.namespace, external_id, media_type, language)
            for media_type in types
        }
        logo = tmdb._image_url(payload.get("logo_path"))
        provider_error = tmdb.TMDBSearchError
    else:
        payload, groups = tvdb.get_company_details_and_works(external_id)
        logo = tvdb.artwork_url(payload.get("logo")) or tvdb.artwork_url(payload.get("image"))
        provider_error = tvdb.TVDBError
    works = {}
    for media_type, rows in groups.items():
        kind = FilmographyWork.Kind.MOVIE if media_type == "movie" else FilmographyWork.Kind.SHOW
        for row in rows:
            if not isinstance(row, dict):
                raise provider_error(_("Провайдер вернул некорректные данные компании."))
            if work := company_work(row, kind, card.provider, language):
                works[kind, work["id"]] = work
    changes = {"profile": company_profile(payload, card.provider), "discovered_works": list(works.values())}
    if logo:
        changes["logo_url"] = logo
    # Сохраняем снимок только после успешной загрузки всех страниц и только для прежней привязки.
    # Save the snapshot only after all pages load and only for the original provider link.
    CompanyProviderMetadata.objects.filter(
        pk=card.pk, company_id=card.company_id, provider=card.provider,
        namespace=card.namespace, external_id=card.external_id,
    ).update(**changes)
