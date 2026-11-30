from urllib.parse import quote

from django.core.cache import cache
from django.http import Http404
from django.urls import reverse

from catalog import tmdb
from catalog.filmography import FILMOGRAPHY_TARGETS, clean_text, filmography_votes, parse_year
from catalog.models import MetadataProvider

from .filmography_open import can_import_filmography_work, open_local_work
from .languages import TMDB_LANGUAGES


def media_recommendations(request, media, kind, language):
    external_id = next((
        card.external_id for card in media.provider_cards.all()
        if card.provider == MetadataProvider.TMDB and card.external_id
    ), None)
    if not external_id or not external_id.isascii() or not external_id.isdecimal():
        return []
    if language not in TMDB_LANGUAGES:
        language = "en"
    media_type = "movie" if kind == "movie" else "tv"
    cache_key = f"tmdb:recommendations:{media_type}:{external_id}:{language}"
    rows = cache.get(cache_key)
    if rows is None:
        try:
            rows = tmdb.get_recommendations(media_type, external_id, language=language)
        except tmdb.TMDBSearchError:
            return []
        cache.set(cache_key, rows, 3600)

    model, owner = FILMOGRAPHY_TARGETS[kind]
    route = "client_movie_detail" if kind == "movie" else "client_series_detail"
    title_field = "title" if kind == "movie" else "name"
    date_field = "release_date" if kind == "movie" else "first_air_date"
    cards = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("adult") or row.get("media_type", media_type) != media_type:
            continue
        tmdb_id = row.get("id")
        if type(tmdb_id) is not int or not 0 < tmdb_id < 2**31:
            continue
        item_id = str(tmdb_id)
        title = clean_text(row.get(title_field)) or clean_text(row.get(f"original_{title_field}"))
        if item_id == str(external_id) or item_id in cards or not title:
            continue
        rating, votes = filmography_votes(row)
        poster = clean_text(row.get("poster_path"), 200)
        cards[item_id] = {
            "title": title,
            "year": parse_year(row.get(date_field)),
            "poster": f"https://image.tmdb.org/t/p/w342{quote(poster)}" if poster.startswith("/") else "",
            "rating": rating,
            "votes": votes,
            "external_work_id": f"tmdb-{kind}-{item_id}",
            "source_url": f"https://www.themoviedb.org/{media_type}/{item_id}",
        }

    links = dict(model.objects.filter(
        provider=MetadataProvider.TMDB, external_id__in=cards,
    ).values_list("external_id", f"{owner}_id"))
    can_import = can_import_filmography_work(request, kind)
    for item_id, card in cards.items():
        if item_id in links:
            card["detail_url"] = reverse(route, args=[links[item_id]], query={"from_recommendations": request.path})
        else:
            card["can_import_work"] = can_import
    return sorted(cards.values(), key=lambda card: (
        card["rating"] is not None, card["rating"] or 0, card["votes"] or 0,
    ), reverse=True)


def open_recommendation(request, media, kind, language):
    work = request.POST.get("work")
    card = next((
        card for card in media_recommendations(request, media, kind, language)
        if card["external_work_id"] == work
    ), None)
    if card is None:
        raise Http404
    return open_local_work(
        request, kind=kind, provider=MetadataProvider.TMDB, external_id=work.rsplit("-", 1)[1],
        title=card["title"], language=language if language in TMDB_LANGUAGES else "en",
        return_parameter="from_recommendations", return_url=request.path,
    )
