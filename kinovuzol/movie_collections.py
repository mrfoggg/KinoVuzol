from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.import_notifications import page_refresh_pending, track_import
from catalog.models import FilmographyWork, MetadataProvider, Movie, MovieCollection, MovieProviderMetadata, SiteSettings
from catalog.tasks import refresh_existing_movie_collections, scan_movie_collections

from .client import local_media_titles, media_group_navigation
from .filmography_open import can_import_filmography_work, open_local_work


def collection_name(collection, language):
    return (
        collection.snapshots.get(language, {}).get("name")
        or collection.snapshots.get("en", {}).get("name")
        or str(collection.pk)
    )


def collection_groups(language, *, collection_id=None, favorite_ids=()):
    cards = MovieProviderMetadata.objects.filter(provider=MetadataProvider.TMDB)
    collections = MovieCollection.objects.filter(
        Q(pk__in=cards.values("tmdb_collection_id")) | Q(pk__in=favorite_ids)
    )
    if collection_id is not None:
        collections = collections.filter(pk=collection_id)
    groups = []
    members = set()
    for collection in collections:
        english = collection.snapshots.get("en", {})
        localized = collection.snapshots.get(language, {})
        parts = {
            external_id: {
                **part,
                **{field: value for field, value in localized.get("parts", {}).get(external_id, {}).items() if value},
            }
            for external_id, part in english.get("parts", {}).items()
        }
        members.update(parts)
        groups.append({
            "id": collection.pk,
            "name": collection_name(collection, language),
            "poster": localized.get("poster") or english.get("poster"),
            "is_favorite": collection.pk in favorite_ids,
            "parts": parts,
        })
    local_movies = dict(cards.filter(external_id__in=members).values_list("external_id", "movie_id"))
    titles = local_media_titles(Movie, local_movies.values(), language)
    url = reverse("client_movie_collections")
    for group in groups:
        group["movies"] = [
            {
                **part, "id": external_id,
                "title": titles.get(local_movies.get(external_id)) or part["title"],
                "detail_url": reverse("client_movie_detail", args=[local_movies[external_id]], query={"from_collection": url})
                if external_id in local_movies else "",
            }
            for external_id, part in sorted(group.pop("parts").items(), key=lambda pair: (
                not pair[1]["date"], pair[1]["date"], pair[1]["title"].casefold(), pair[0],
            ))
        ]
    return sorted(groups, key=lambda group: (group["name"].casefold(), group["id"]))


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def movie_collections(request):
    url = reverse("client_movie_collections")
    can_refresh = request.user.has_perm("catalog.change_movie")
    pending = page_refresh_pending(request)
    title = _("Коллекции")
    language = (SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE).split("-")[0].lower()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_collection_movie":
            collection_id = request.POST.get("collection_id", "")
            if not collection_id.isascii() or not collection_id.isdecimal() or len(collection_id) > 10:
                raise Http404
            collection = get_object_or_404(MovieCollection, pk=int(collection_id))
            external_id = request.POST.get("movie_id", "")
            part = collection.snapshots.get("en", {}).get("parts", {}).get(external_id)
            if part is None:
                raise Http404
            return open_local_work(
                request, kind=FilmographyWork.Kind.MOVIE, provider=MetadataProvider.TMDB,
                external_id=external_id, title=part["title"], language=language,
                return_parameter="from_collection", return_url=url,
            )
        task = {
            "scan_collections": scan_movie_collections,
            "refresh_collections": refresh_existing_movie_collections,
        }.get(action)
        if task is None or not can_refresh:
            raise PermissionDenied
        if not pending:
            try:
                result = task.delay()
            except (OperationalError, RedisError):
                messages.error(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
            else:
                track_import(
                    request, result, "TMDB", title, bulk=True, staged=True, refresh_path=request.path,
                    allow_partial=True,
                )
        return redirect(url)

    favorite_ids = set(request.user.moviecollectionfavorite_set.values_list("collection_id", flat=True))
    collections = collection_groups(language, favorite_ids=favorite_ids)
    context = {
        "section": "client_movie_collections",
        "section_title": title,
        "collections": collections,
        "catalog_group_links": media_group_navigation(collections),
        "collections_pending": pending,
        "can_refresh_collections": can_refresh,
        "can_add_collection_movie": can_import_filmography_work(request, FilmographyWork.Kind.MOVIE),
    }
    fragment = request.headers.get("X-Media-Detail-Fragment") == "1"
    response = render(request, "client/movie_collections.html" if fragment else "client/home.html", context)
    patch_vary_headers(response, ("X-Media-Detail-Fragment",))
    return response
