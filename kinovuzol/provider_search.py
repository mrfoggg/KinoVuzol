import sqlite3
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog import tmdb, tvdb
from catalog.filmography import clean_text
from catalog.import_notifications import track_import
from catalog.imdb_catalog import create_imdb_card, existing_cards, search_imdb
from catalog.imdb_ids import normalize_imdb_id
from catalog.imdb_provider_link import linked_imdb_id
from catalog.tasks import fill_search_result_providers, queue_all_media_updates, queue_person_updates
from catalog.media_import import import_tmdb_movie, import_tmdb_tv_show
from catalog.tvdb_import import create_tvdb_series, import_tvdb_movie
from catalog.viewing import ViewingActionUnavailable, ViewingPlaybackActive, update_viewing
from catalog.models import MetadataProvider, Movie, Person, PersonProviderMetadata, TVShow

from .catalog_progress import add_catalog_progress
from .languages import TMDB_LANGUAGES


PROVIDERS = (*MetadataProvider.choices, ("imdb", "IMDb"))
PROVIDER_CODES = dict(PROVIDERS)


def provider_search_context(request, settings, *, is_movie=False, is_person=False):
    priority = settings.movie_provider_priority if is_movie or is_person else settings.tv_provider_priority
    default = next((code for code in priority if code in PROVIDER_CODES), MetadataProvider.TMDB)
    source = request.GET.get("search_provider")
    source = source if source in PROVIDER_CODES else default
    query = request.GET.get("provider_query", "").strip()[:200]
    language = settings.default_metadata_language or request.LANGUAGE_CODE
    model = Person if is_person else Movie if is_movie else TVShow
    context = {
        "provider_search_people": is_person,
        "provider_search_can_add": can_add_media(request, model),
        "provider_search_options": PROVIDERS,
        "provider_search_source": source,
        "provider_search_query": query,
        "provider_search_preserved": [
            (key, values) for key, values in request.GET.lists()
            if key not in {"provider_query", "search_provider"} and (not is_person or key != "page")
        ],
    }
    if not query:
        return context

    try:
        rows = person_search_results(source, query, language) if is_person else search_results(
            source, query, language, is_movie=is_movie,
        )
        ids = [row["id"] for row in rows]
        if source == "imdb":
            existing = existing_cards(model, ids)
        else:
            existing = dict(model.objects.filter(
                provider_cards__provider=source, provider_cards__external_id__in=ids,
            ).values_list("provider_cards__external_id", "pk"))
        for row in rows:
            local_id = existing.get(row["id"])
            if local_id is not None:
                route = "client_person_detail" if is_person else "client_movie_detail" if is_movie else "client_series_detail"
                row["detail_url"] = reverse(route, args=[local_id])
                if not is_person:
                    row["item_id"] = local_id
        if not is_person:
            add_catalog_progress(request.user, rows, settings)
        context["provider_search_results"] = rows
    except (tmdb.TMDBSearchError, tvdb.TVDBError, sqlite3.Error):
        context["provider_search_error"] = _("Не удалось получить результаты поиска. Повторите позже.")
    return context


def search_results(source, query, language, *, is_movie):
    if source == "imdb":
        rows = search_imdb("movie" if is_movie else "tvshow", query=query)
        return [
            {
                "id": row["id"], "title": row["name"], "year": row["year"],
                "url": f"https://www.imdb.com/title/{row['id']}/",
            }
            for row in rows[:20]
        ]
    if source == MetadataProvider.TVDB:
        search = tvdb.search_movies if is_movie else tvdb.search_series
        return [
            {
                "id": str(row["id"]), "title": row["name"], "year": row["first_air_date"][:4],
                "overview": row.get("overview"),
                "url": row["source_url"] or "https://www.thetvdb.com/search?" + urlencode({"query": row["name"]}),
            }
            for row in search(query, language=language)[:20]
        ]
    search = tmdb.search_movies if is_movie else tmdb.search_tv_shows
    kind = "movie" if is_movie else "tv"
    return [
        {
            "id": str(row["id"]), "title": row.get("title" if is_movie else "name") or row["id"],
            "overview": row.get("overview"),
            "year": (row.get("release_date" if is_movie else "first_air_date") or "")[:4],
            "url": f"https://www.themoviedb.org/{kind}/{row['id']}",
        }
        for row in search(query, page="1", language=language)["results"]
    ]


def tmdb_person_photo(value):
    path = clean_text(value, 200)
    return f"https://image.tmdb.org/t/p/w185{quote(path)}" if path.startswith("/") else ""


def person_search_results(source, query, language):
    language = language if language in TMDB_LANGUAGES else "en"
    if source == "imdb":
        return [
            {"id": row["id"], "title": row["name"], "year": row["year"],
             "url": f"https://www.imdb.com/name/{row['id']}/"}
            for row in search_imdb("person", query=query)[:20]
        ]
    if source == MetadataProvider.TVDB:
        return [
            {"id": str(row["id"]), "title": row["name"], "photo": row["photo"],
             "url": row["source_url"] or "https://www.thetvdb.com/search?" + urlencode({"query": row["name"]})}
            for row in tvdb.search_people(query, language=language)[:20] if row["name"]
        ]
    return [
        {"id": str(row["id"]), "title": row["name"], "photo": tmdb_person_photo(row.get("profile_path")),
         "url": f"https://www.themoviedb.org/person/{row['id']}"}
        for row in tmdb.search_people(query, language=language)[:20] if clean_text(row.get("name"))
    ]


def add_person_search_result(request, settings):
    if not can_add_media(request, Person):
        raise PermissionDenied
    source = request.POST.get("source")
    external_id = request.POST.get("external_id", "")
    if request.POST.get("operation") != "add" or source not in PROVIDER_CODES:
        return HttpResponseBadRequest()
    language = settings.default_metadata_language or request.LANGUAGE_CODE
    language = language if language in TMDB_LANGUAGES else "en"
    try:
        if source == "imdb":
            if not normalize_imdb_id(external_id, person=True):
                return HttpResponseBadRequest()
            existing = existing_cards(Person, [external_id]).get(external_id)
            if existing:
                return redirect("client_person_detail", existing)
            results = search_imdb("person", imdb_id=external_id, include_details=True)
            if not results:
                messages.error(request, _("Ничего не найдено."))
                return redirect(request.get_full_path())
            return redirect("client_person_detail", create_imdb_card(Person, results[0]))
        if not (external_id.isascii() and external_id.isdecimal() and len(external_id) <= 10
                and 1 <= int(external_id) <= 2147483647):
            return HttpResponseBadRequest()
        return add_remote_person(request, source, int(external_id), language)
    except (tmdb.TMDBSearchError, tvdb.TVDBError, sqlite3.Error, IntegrityError):
        messages.error(request, _("Не удалось добавить карточку. Повторите позже."))
        return redirect(request.get_full_path())


def add_remote_person(request, source, external_id, language):
    cards = PersonProviderMetadata.objects.filter(provider=source, external_id=str(external_id))
    existing = cards.first()
    if existing:
        return redirect("client_person_detail", existing.person_id)
    if source == MetadataProvider.TMDB:
        payload = tmdb.get_person_details(external_id, language)
        imdb_id = normalize_imdb_id(payload.get("imdb_id"), person=True)
        photo = tmdb_person_photo(payload.get("profile_path"))
    else:
        payload = tvdb.get_person_filmography(external_id)
        if not isinstance(payload, dict) or payload.get("id") != external_id:
            raise tvdb.TVDBError(_("Не удалось добавить карточку. Повторите позже."))
        imdb_id = tvdb.imdb_remote_id(payload, person=True)
        photo = tvdb.artwork_url(payload.get("image"))
    name = clean_text(payload.get("name"), 255)
    if not name:
        messages.error(request, _("Не удалось добавить карточку. Повторите позже."))
        return redirect(request.get_full_path())

    try:
        with transaction.atomic():
            person_id = existing_cards(Person, [imdb_id]).get(imdb_id) if imdb_id else None
            person = Person.objects.select_for_update().filter(pk=person_id).first() if person_id else None
            if person is not None and person.provider_cards.filter(provider=source).exists():
                return redirect("client_person_detail", person.pk)
            person = person or Person.objects.create(name=name)
            card = PersonProviderMetadata.objects.create(
                person=person, provider=source, external_id=str(external_id),
                name=name, photo_url=photo, imdb_id=imdb_id,
            )
    except IntegrityError:
        # Одновременный импорт того же внешнего ID уже мог сохранить карточку.
        # A concurrent import may have already saved this external ID.
        existing = cards.first()
        if existing is None:
            raise
        return redirect("client_person_detail", existing.person_id)

    detail_path = reverse("client_person_detail", args=[person.pk])
    try:
        result = queue_person_updates.delay(str(person.pk), [(str(card.pk), source)], language)
    except (OperationalError, RedisError):
        messages.warning(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
    else:
        track_import(request, result, _("Все провайдеры"), person, bulk=True, staged=True, refresh_path=detail_path)
    return redirect(detail_path)


def can_add_media(request, model):
    return request.user.has_perm(f"catalog.add_{model._meta.model_name}")


def add_search_result(request, settings, *, is_movie):
    model = Movie if is_movie else TVShow
    if not can_add_media(request, model):
        raise PermissionDenied
    source = request.POST.get("source")
    external_id = request.POST.get("external_id", "")
    operation = request.POST.get("operation")
    if source not in PROVIDER_CODES or operation not in {"add", "plan_watch"}:
        return HttpResponseBadRequest()
    if source == "imdb":
        if not normalize_imdb_id(external_id):
            return HttpResponseBadRequest()
    elif not (external_id.isascii() and external_id.isdecimal() and len(external_id) <= 10
              and 1 <= int(external_id) <= 2147483647):
        return HttpResponseBadRequest()

    language = settings.default_metadata_language or request.LANGUAGE_CODE
    try:
        if source == "imdb":
            entries = search_imdb(model._meta.model_name, imdb_id=external_id, include_details=True)
            if not entries:
                messages.error(request, _("Ничего не найдено."))
                return redirect(request.get_full_path())
        with transaction.atomic():
            if source == "imdb":
                already_exists = is_movie and existing_cards(model, [external_id]).get(external_id)
                media = model.objects.get(pk=create_imdb_card(model, entries[0]))
                created = is_movie and not already_exists
            elif source == MetadataProvider.TVDB:
                importer = import_tvdb_movie if is_movie else create_tvdb_series
                media, created = importer(int(external_id))
            else:
                importer = import_tmdb_movie if is_movie else import_tmdb_tv_show
                media, created = importer(int(external_id), language=language)
            if operation == "plan_watch":
                try:
                    update_viewing(request.user, media, operation)
                except ViewingPlaybackActive:
                    messages.warning(request, _("Остановите воспроизведение в Jellyfin, чтобы изменить статус."))
                except ViewingActionUnavailable as error:
                    messages.warning(request, str(error))
            # После сохранения фильма полный импорт загружает титры и привязывает провайдеров.
            # After the movie is saved, the full import loads credits and links providers.
            if is_movie and created and request.user.has_perm("catalog.change_movie"):
                transaction.on_commit(lambda: queue_search_movie_update(request, media, language))
            elif linked_imdb_id(media):
                transaction.on_commit(lambda: queue_provider_linking(request, media, is_movie, language))
    except (tmdb.TMDBSearchError, tvdb.TVDBError, sqlite3.Error, IntegrityError):
        messages.error(request, _("Не удалось добавить карточку. Повторите позже."))
    else:
        messages.success(request, _("Карточка добавлена в каталог."))
    return redirect(request.get_full_path())


def queue_search_movie_update(request, movie, language):
    try:
        result = queue_all_media_updates.delay("movie", [str(movie.pk)], language)
    except (OperationalError, RedisError):
        messages.warning(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
    else:
        track_import(
            request, result, _("Все провайдеры"), movie, bulk=True, staged=True,
            refresh_path=reverse("client_movie_detail", args=[movie.pk]),
        )


def queue_provider_linking(request, media, is_movie, language):
    try:
        fill_search_result_providers.delay("movie" if is_movie else "show", str(media.pk), language)
    except (OperationalError, RedisError):
        messages.warning(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
