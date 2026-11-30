from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.filmography import local_filmography_media
from catalog.import_notifications import is_full_detail_get, page_refresh_pending, track_import
from catalog.imdb_ids import normalize_imdb_id
from catalog.models import (
    CastCredit, Episode, FilmographyCredit, FilmographyWork, JellyfinViewingSummary, MetadataProvider, Movie, Person,
    PersonFavorite, Season, SiteSettings, TVShow, ViewingAttempt,
)

from catalog.tasks import queue_person_updates
from catalog.tvdb import artwork_url

from .catalog_progress import add_catalog_progress
from .client import CATALOGS, catalog_context, jellyfin_link_exists
from .languages import TMDB_LANGUAGES
from .movie_detail import catalog_return_url, episode_still, media_detail_url, prioritized_cards, translated_values
from .filmography_open import IMPORTABLE_WORKS, can_import_filmography_work, open_local_work
from .sort_preferences import SORT_ACTIONS, save_catalog_sort


WORK_TYPES = {
    "movie": ("movie", "release_date", Movie, _("Фильмы")),
    "show": ("series", "first_air_date", TVShow, _("Сериалы")),
    "season": ("season", "air_date", Season, _("Сезоны")),
    "episode": ("episode", "air_date", Episode, _("Эпизоды")),
}

CATALOG_SECTIONS = {
    "movie": "client_movies", "show": "client_series", "season": "client_seasons", "episode": "client_episodes",
}
ALL_FILMOGRAPHY_PROVIDERS = "all"
COMBINED_FILMOGRAPHY_KIND = "movie_show"
COMBINED_WORK_KINDS = ("movie", "show")


def open_filmography_work(request, person, language):
    work_id = request.POST.get("work", "")
    if not (work_id.isascii() and work_id.isdecimal() and len(work_id) < 19):
        raise Http404
    work = get_object_or_404(
        FilmographyWork.objects.filter(
            filmographycredit__person_card__person=person,
            kind__in=IMPORTABLE_WORKS, provider__in=MetadataProvider.values,
        ).distinct(),
        pk=int(work_id),
    )
    return open_local_work(
        request, kind=work.kind, provider=work.provider, external_id=work.external_id,
        title=work.localized_title(language), language=language, return_parameter="from_filmography",
    )


def filmography(person, language, settings, user, provider=ALL_FILMOGRAPHY_PROVIDERS, *, return_to):
    credits = CastCredit.objects.filter(person_card__person=person).select_related(
        "person_card", *(f"{kind}_card__{kind}" for kind in WORK_TYPES),
    ).prefetch_related(*(f"{kind}_card__translations" for kind in WORK_TYPES))
    rows = {}
    imported_credits = FilmographyCredit.objects.filter(person_card__person=person).select_related("person_card", "work")
    # Отбираем титры до объединения карточек, чтобы роли принадлежали выбранному поставщику.
    # Filter credits before merging cards so roles come from the selected provider.
    if provider != ALL_FILMOGRAPHY_PROVIDERS:
        credits = credits.filter(person_card__provider=provider)
        imported_credits = imported_credits.filter(person_card__provider=provider)
    imported = list(imported_credits)
    local_media = local_filmography_media(imported)

    def add_credit(key, credit, title, year, url, poster="", aliases=(), *, release_date=None):
        row = rows.setdefault(key, {
            "title": title, "year": year, "detail_url": url, "in_library": bool(url), "roles": set(), "providers": set(),
            "item_id": key[1] if url else None, "credit_roles": set(), "title_aliases": set(),
        })
        row["poster"] = row.get("poster") or poster
        row["release_date"] = row.get("release_date") or release_date
        row["providers"].add(credit.person_card.provider)
        row["title_aliases"].update(alias for alias in (title, *aliases) if alias)
        row["credit_roles"].add((credit.character, credit.job or credit.department))
        role = " · ".join(filter(None, (credit.character, credit.job or credit.department)))
        if role:
            row["roles"].add(role)

    # Привязанные работы объединяем по местной карточке, даже если титры пришли от разных провайдеров.
    # Group linked works by their local card even when credits come from different providers.
    for credit in credits:
        for kind, (route, date_field, _model, _label) in WORK_TYPES.items():
            card = getattr(credit, f"{kind}_card")
            if card is None:
                continue
            media = getattr(card, kind)
            key = (kind, media.pk)
            title = translated_values(card, language, ("title",))["title"]
            date = getattr(card, date_field)
            url = media_detail_url(f"client_{route}_detail", media.pk, return_to)
            add_credit(key, credit,
                       title or getattr(card, "original_title", "") or str(media),
                       date.year if date else None, url, release_date=date)
            break

    for credit in imported:
        work = credit.work
        work_key = (work.provider, work.kind, work.external_id)
        media = local_media.get(work_key)
        key = (work.kind, media.pk) if media else (work.kind, work.provider, work.external_id)
        title = work.localized_title(language)
        url = media_detail_url(f"client_{WORK_TYPES[work.kind][0]}_detail", media.pk, return_to) if media else ""
        if title or media:
            add_credit(
                key, credit, title or str(media), work.year, url, work.artwork, (work.title, *work.titles.values()),
                release_date=work.release_date,
            )
            if not media and work.kind in IMPORTABLE_WORKS:
                rows[key]["external_work_id"] = work.pk
                if work.provider == MetadataProvider.TMDB:
                    rows[key]["tmdb_rating"] = work.tmdb_vote_average

    sections = {}
    for kind, (_route, date_field, model, _label) in WORK_TYPES.items():
        works = {key: row for key, row in rows.items() if key[0] == kind}
        if not works:
            continue
        local_ids = [key[1] for key, row in works.items() if row["in_library"]]
        history_items = Q(item_id=OuterRef("pk"))
        # У сериала и сезона история может состоять только из записей отдельных эпизодов.
        # A show or season may have history recorded only for individual episodes.
        if kind == "show":
            history_items |= Q(item__episode__season__show_id=OuterRef("pk"))
        elif kind == "season":
            history_items |= Q(item__episode__season_id=OuterRef("pk"))
        media_items = model.objects.filter(pk__in=local_ids).annotate(
            has_jellyfin=jellyfin_link_exists(),
            has_viewing_history=(
                Exists(ViewingAttempt.objects.filter(history_items, user=user))
                | Exists(JellyfinViewingSummary.objects.filter(
                    history_items, Q(played=True) | Q(play_count__gt=0), user=user,
                ))
            ),
        ).prefetch_related("provider_cards__translations")
        priority = settings.movie_provider_priority if kind == "movie" else settings.tv_provider_priority
        if provider != ALL_FILMOGRAPHY_PROVIDERS:
            priority = tuple(dict.fromkeys((provider, *priority)))
        for media in media_items:
            cards = prioritized_cards(media.provider_cards.all(), priority)
            row = works[kind, media.pk]
            row["release_date"] = next(
                (getattr(card, date_field) for card in cards if getattr(card, date_field)), row["release_date"],
            )
            row["has_jellyfin"] = media.has_jellyfin
            row["has_viewing_history"] = media.has_viewing_history
            row["poster"] = next((
                url for card in cards if (url := filmography_poster(card, kind, language))
            ), row["poster"])
        for row in works.values():
            if row["release_date"]:
                row["year"] = row["release_date"].year
            row["roles"] = sorted(row["roles"], key=str.casefold)
            row["providers"] = [
                {
                    "code": provider.value,
                    "label": provider.label,
                    "rating": row.get("tmdb_rating") if provider == MetadataProvider.TMDB else None,
                }
                for provider in MetadataProvider if provider.value in row["providers"]
            ]
        sections[kind] = sorted(works.values(), key=lambda row: (-(row["year"] or 0), row["title"].casefold()))
    return sections


def filmography_poster(card, kind, language):
    if kind == "episode":
        return episode_still(card, "w300")
    if card.provider == MetadataProvider.TMDB:
        path = translated_values(card, language, ("poster_path",))["poster_path"]
        if path and path.startswith("/"):
            return f"https://image.tmdb.org/t/p/w342{quote(path)}"
    return artwork_url(card.poster_url)


def filmography_catalog(request, person, kind, works_by_kind, settings, catalog_page, *, import_kinds):
    mixed_media = kind == COMBINED_FILMOGRAPHY_KIND
    kinds = COMBINED_WORK_KINDS if mixed_media else (kind,)
    section = "client_filmography" if mixed_media else CATALOG_SECTIONS[kind]

    def load_kind_rows(media_kind, works, company_filter, person_filter, *, include_viewing):
        local_rows = {row["item_id"]: row for row in works if row["item_id"] is not None}
        external_rows = [row for row in works if row["item_id"] is None]
        # У импортированной работы титры человека могут быть доступны до загрузки локальной карточки.
        # An imported work can have credits for this person before its local card is loaded.
        matches_person = person_filter.selection in {"", str(person.pk)}
        selected_role = person_filter.role
        matching_rows = [
            row for row in works if matches_person and (
                not selected_role or any(
                    selected_role in {f"character:{character}", f"job:{job}"}
                    for character, job in row["credit_roles"]
                )
            )
        ]
        if person_filter.selection or selected_role:
            person_filter.extra_item_ids = {row["item_id"] for row in matching_rows if row["item_id"] is not None}
        catalog_rows = CATALOGS[CATALOG_SECTIONS[media_kind]](
            request, company_filter, person_filter, include_viewing=include_viewing, item_ids=local_rows, settings=settings,
        )
        rows = []
        for catalog_row in catalog_rows:
            work = local_rows[catalog_row["item_id"]]
            providers = {provider["code"]: provider for provider in catalog_row["providers"]}
            for provider in work["providers"]:
                providers.setdefault(provider["code"], provider)
            rows.append({
                **catalog_row, **work,
                "poster": work["poster"] or catalog_row["poster"],
                "year": work["year"] or catalog_row["year"],
                "providers": list(providers.values()),
                "title_aliases": (*work["title_aliases"], *catalog_row["title_aliases"]),
            })
        if not company_filter.selection and request.GET.get("jellyfin") != "yes":
            candidates = matching_rows if person_filter.selection or selected_role else external_rows
            rows.extend({
                **row, "can_import_work": media_kind in import_kinds, "providers": list(row["providers"]), "imdb_ids": (), "production_statuses": {},
                "tmdb_rating": row.get("tmdb_rating"), "imdb_rating": None, "personal_rating": None, "viewing": None,
            } for row in candidates if row["item_id"] is None)
        return rows

    def load_rows(company_filter, person_filter, *, include_viewing):
        result = []
        for media_kind in kinds:
            rows = load_kind_rows(
                media_kind, works_by_kind.get(media_kind, ()), company_filter, person_filter,
                include_viewing=include_viewing,
            )
            if mixed_media:
                for row in rows:
                    row["media_kind_label"] = IMPORTABLE_WORKS[media_kind][1].label
            result.extend(rows)
        return result

    credits = {
        (person.pk, person.name, character, job)
        for media_kind in kinds for row in works_by_kind.get(media_kind, ()) for character, job in row["credit_roles"]
    } if request.GET.get("filter") in {"people", "roles"} else ()
    context = catalog_context(
        request, section, settings, catalog_page, load_rows, extra_credits=credits, anchor="#filmography-title",
        include_release_date=True, default_sort="-year", mixed_media=mixed_media, remember_sort=True, filmography=True,
    )
    context["is_mixed_filmography"] = mixed_media
    return context


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def person_detail(request, person_id):
    person = get_object_or_404(Person.objects.select_related("imdb_card").prefetch_related("provider_cards"), pk=person_id)
    favorites = PersonFavorite.objects.filter(user=request.user, person=person)
    if request.method == "POST":
        action = request.POST.get("action")
        if action in SORT_ACTIONS:
            section = CATALOG_SECTIONS.get(request.GET.get("kind"), "client_filmography")
            return save_catalog_sort(request, section, filmography=True)
        if action == "add_person_favorite":
            favorites.get_or_create(user=request.user, person=person)
            return redirect(request.get_full_path())
        if action == "remove_person_favorite":
            favorites.delete()
            return redirect(request.get_full_path())
    settings = SiteSettings.get_solo()
    language = (settings.default_metadata_language or request.LANGUAGE_CODE).split("-", 1)[0]
    cards = prioritized_cards(person.provider_cards.all(), settings.movie_provider_priority)
    refresh_cards = [card for card in cards if card.provider in MetadataProvider.values]
    refresh_unavailable_reason = ""
    if not refresh_cards:
        refresh_unavailable_reason = _("У человека нет привязки к TMDB или TheTVDB.")
    elif not request.user.has_perm("catalog.change_person"):
        refresh_unavailable_reason = _("Для обновления фильмографии нужно право редактирования человека.")
    is_fragment = request.headers.get("X-Media-Detail-Fragment") == "1"
    is_catalog_fragment = request.headers.get("X-Catalog-Fragment") == "1"
    manual_refresh = request.method == "POST"
    if manual_refresh:
        if request.POST.get("action") == "open_filmography_work":
            return open_filmography_work(request, person, language)
        if request.POST.get("action"):
            return redirect(reverse("client_person_detail", args=[person.pk]) + "#filmography-title")
        if refresh_unavailable_reason:
            raise PermissionDenied

    cards_to_refresh = []
    if manual_refresh or (is_full_detail_get(request) and not refresh_unavailable_reason):
        cards_to_refresh = [
            card for card in refresh_cards if manual_refresh or settings.auto_refresh_person or not card.filmography_loaded
        ]
    if cards_to_refresh and not page_refresh_pending(request):
        try:
            result = queue_person_updates.delay(
                str(person.pk), [(str(card.pk), card.provider) for card in cards_to_refresh],
                language if language in TMDB_LANGUAGES else "en",
            )
        except (OperationalError, RedisError):
            messages.error(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
        else:
            track_import(request, result, _("Все провайдеры"), person, bulk=True, staged=True, refresh_path=request.path)
    if manual_refresh:
        return redirect(request.get_full_path())
    portrait = next((card.photo_url for card in cards if card.photo_url), "")
    links = [
        {"label": "TMDB", "url": f"https://www.themoviedb.org/person/{quote(card.external_id, safe='')}"}
        for card in cards if card.provider == MetadataProvider.TMDB and card.external_id
    ]
    imdb_ids = dict.fromkeys(normalize_imdb_id(value, person=True) for value in (
        getattr(getattr(person, "imdb_card", None), "imdb_id", ""), *(card.imdb_id for card in cards),
    ))
    links.extend({"label": "IMDb", "url": f"https://www.imdb.com/name/{imdb_id}/"} for imdb_id in imdb_ids if imdb_id)
    return_to = request.get_full_path()
    works = filmography(person, language, settings, request.user, return_to=return_to)
    provider_codes = {provider["code"] for rows in works.values() for row in rows for provider in row["providers"]}
    choices = {ALL_FILMOGRAPHY_PROVIDERS: _("Все провайдеры")}
    choices.update((card.provider, card.get_provider_display()) for card in refresh_cards if card.provider in provider_codes)
    selected_provider = request.GET.get("filmography_provider")
    if selected_provider not in choices:
        selected_provider = ALL_FILMOGRAPHY_PROVIDERS
    kind_choices = [(kind, WORK_TYPES[kind][3]) for kind in works]
    if any(kind in works for kind in COMBINED_WORK_KINDS):
        kind_choices.insert(0, (COMBINED_FILMOGRAPHY_KIND, _("Фильмы и сериалы")))
    selected_kind = request.GET.get("kind")
    if selected_kind not in dict(kind_choices):
        selected_kind = kind_choices[0][0] if kind_choices else None
    catalog = {}
    import_kinds = {kind for kind in IMPORTABLE_WORKS if can_import_filmography_work(request, kind)}
    if selected_kind:
        catalog_page = request.GET.get("catalog_page") or request.GET.get(f"{selected_kind}_page")
        request.GET = request.GET.copy()
        for parameter in ("catalog_page", *(f"{kind}_page" for kind in WORK_TYPES)):
            request.GET.pop(parameter, None)
        request.GET["kind"] = selected_kind
        selected_works = works if selected_provider == ALL_FILMOGRAPHY_PROVIDERS else filmography(
            person, language, settings, request.user, selected_provider, return_to=return_to,
        )
        catalog = filmography_catalog(
            request, person, selected_kind, selected_works, settings, catalog_page, import_kinds=import_kinds,
        )
        catalog["is_filmography"] = True
        if is_catalog_fragment:
            response = render(request, "client/catalog_results.html", catalog)
            patch_vary_headers(response, ("X-Media-Detail-Fragment", "X-Catalog-Fragment"))
            return response
    highlights = sorted(
        (dict(row, can_import_work=kind in import_kinds)
         for kind in IMPORTABLE_WORKS for row in works.get(kind, ())),
        key=lambda row: (not row["poster"], not row["in_library"], -len(row["providers"])),
    )
    provider_sections = []
    for card in refresh_cards:
        biography = (card.biographies.get(language) or card.biographies.get("en")
                     or next((text for text in card.biographies.values() if text), ""))
        featured = [row for row in highlights if any(
            provider["code"] == card.provider for provider in row["providers"]
        )][:8]
        if biography or featured:
            provider_sections.append({"code": card.provider, "label": card.get_provider_display(), "biography": biography, "featured": featured})
    add_catalog_progress(request.user, [row for section in provider_sections for row in section["featured"]], settings)
    template = "client/person_detail.html" if is_fragment else "client/home.html"
    response = render(request, template, {
        "section": "client_people",
        "section_title": person.name,
        "person_detail": True,
        "is_person_favorite": favorites.exists(),
        "credits_return_url": catalog_return_url(
            request, "from_credits",
            {"client_movie_detail", "client_series_detail", "client_season_detail", "client_episode_detail"},
            "movie-credits", allowed_anchors={"movie-credits-cast", "movie-credits-crew"},
        ),
        "portrait": portrait,
        "person_sources": links,
        "person_admin_url": reverse("admin:catalog_person_change", args=[person.pk]) if (
            request.user.is_staff and request.user.has_perm("catalog.view_person")
        ) else "",
        "refresh_unavailable_reason": refresh_unavailable_reason,
        "page_refresh_pending": page_refresh_pending(request),
        **catalog,
        "filmography_kinds": kind_choices,
        "selected_filmography_kind": selected_kind,
        "filmography_provider_choices": choices if provider_codes else {},
        "selected_filmography_provider": selected_provider,
        "person_provider_sections": provider_sections,
    })
    patch_vary_headers(response, ("X-Media-Detail-Fragment", "X-Catalog-Fragment"))
    return response
