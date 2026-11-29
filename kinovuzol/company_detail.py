from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import resolve
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.filmography import FILMOGRAPHY_TARGETS, parse_release_date
from catalog.import_notifications import is_full_detail_get, page_refresh_pending, track_import
from catalog.models import Company, CompanyCredit, MediaKind, MetadataProvider, Movie, Season, SiteSettings, TVShow
from catalog.tasks import queue_company_updates

from .client import CATALOGS, catalog_context
from .filmography_open import can_import_filmography_work, open_local_work
from .image_urls import company_logo_image
from .languages import TMDB_LANGUAGES
from .movie_detail import catalog_return_url, prioritized_cards


MEDIA_RETURN_LABELS = {
    "client_movie_detail": _("К фильму"),
    "client_series_detail": _("К сериалу"),
    "client_season_detail": _("К сезону"),
}

COMBINED_KIND = "movie_show"
COMBINED_MEDIA = {"movie": MediaKind.MOVIE, "show": MediaKind.TV_SHOW}

PROFILE_FIELDS = {
    "country": _("Страна"),
    "headquarters": _("Штаб-квартира"),
    "company_type": _("Тип компании"),
    "parent": _("Материнская компания"),
    "active_from": _("Начало деятельности"),
    "active_to": _("Окончание деятельности"),
    "aliases": _("Другие названия"),
}

COMPANY_WORKS = {
    "movie": ("client_movies", _("Фильмы")),
    "show": ("client_series", _("Сериалы")),
    "season": ("client_seasons", _("Сезоны")),
}


def add_company_roles(rows, credits, kinds):
    if not rows:
        return
    item_ids = [row["item_id"] for row in rows]
    media_fields = {
        "movie": "movie_card__movie_id",
        "show": "show_card__show_id",
        # Для сезона берём роли из титров его сериала.
        # Use credits from the parent show for a season.
        "season": "show_card__show__seasons__pk",
    }
    labels = dict(CompanyCredit.Role.choices)
    roles_by_item = defaultdict(set)
    for kind in kinds:
        field = media_fields[kind]
        entries = credits.filter(**{f"{field}__in": item_ids}).values_list(field, "role", "source_type").distinct()
        for item_id, role, source_type in entries:
            label = source_type if role == CompanyCredit.Role.UNKNOWN and source_type else labels.get(role, role)
            roles_by_item[item_id].add(str(label))
    for row in rows:
        row["roles"] = sorted(roles_by_item[row["item_id"]], key=str.casefold)


def discovered_company_works(cards, import_kinds):
    local_ids = defaultdict(set)
    external = defaultdict(list)
    for card in cards:
        for kind in COMBINED_MEDIA:
            works = {row["id"]: row for row in card.discovered_works if row["kind"] == kind}
            if not works:
                continue
            model, relation = FILMOGRAPHY_TARGETS[kind]
            links = dict(model.objects.filter(
                provider=card.provider, external_id__in=works,
            ).values_list("external_id", f"{relation}_id"))
            local_ids[kind].update(links.values())
            for external_id, work in works.items():
                if external_id not in links:
                    rating = Decimal(work["rating"]) if work["rating"] is not None else None
                    external[kind].append({
                        "item_id": None, "title": work["title"], "title_aliases": (work["title"],),
                        "release_date": parse_release_date(work["release_date"]), "year": work["year"],
                        "poster": work["poster"], "can_import_work": kind in import_kinds,
                        "external_work_id": f"{card.provider}-{kind}-{external_id}",
                        "providers": [{"code": card.provider, "label": card.get_provider_display(), "rating": rating}],
                        "tmdb_rating": rating, "imdb_ids": (), "imdb_rating": None, "personal_rating": None,
                        "viewing": None, "production_statuses": {},
                        "discovered_key": (card.provider, external_id),
                    })
    return local_ids, external


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def company_detail(request, company_id):
    company = get_object_or_404(Company.objects.prefetch_related("provider_cards"), pk=company_id)
    settings = SiteSettings.get_solo()
    cards = prioritized_cards(company.provider_cards.all(), settings.movie_provider_priority)
    refresh_cards = [card for card in cards if card.provider in MetadataProvider.values and card.external_id]
    language = (settings.default_metadata_language or request.LANGUAGE_CODE).split("-", 1)[0]
    if language not in TMDB_LANGUAGES:
        language = "en"
    if request.method == "POST" and request.POST.get("action") == "open_filmography_work":
        provider, _provider_separator, remainder = request.POST.get("work", "").partition("-")
        kind, _kind_separator, external_id = remainder.partition("-")
        if (
            provider not in MetadataProvider.values or kind not in COMBINED_MEDIA
            or not external_id.isascii() or not external_id.isdecimal() or len(external_id) > 10
        ):
            raise Http404
        work = next((
            work for card in refresh_cards if card.provider == provider for work in card.discovered_works
            if work["kind"] == kind and work["id"] == external_id
        ), None)
        if work is None:
            raise Http404
        return open_local_work(
            request, kind=kind, provider=provider, external_id=external_id, title=work["title"],
            language=language, return_parameter="from_company",
        )

    unavailable = ""
    if not refresh_cards:
        unavailable = _("У компании нет привязки к TMDB или TheTVDB.")
    elif not request.user.has_perm("catalog.change_company"):
        unavailable = _("Для обновления данных нужно право редактирования компании.")
    pending = page_refresh_pending(request)
    manual_refresh = request.method == "POST"
    catalog_fragment = request.headers.get("X-Catalog-Fragment") == "1"
    detail_fragment = request.headers.get("X-Media-Detail-Fragment") == "1"
    if manual_refresh and unavailable:
        raise PermissionDenied

    cards_to_refresh = []
    if not pending and not unavailable:
        if manual_refresh:
            cards_to_refresh = refresh_cards
        elif is_full_detail_get(request):
            # Профиль и работы сохраняются вместе. Пустой профиль означает, что снимок ещё не загружен.
            # The profile and works are saved together. An empty profile means no snapshot has been loaded.
            cards_to_refresh = [card for card in refresh_cards if not card.profile]
    if cards_to_refresh:
        try:
            result = queue_company_updates.delay(
                str(company.pk), [(str(card.pk), card.provider) for card in cards_to_refresh],
                language,
            )
        except (OperationalError, RedisError):
            messages.error(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
        else:
            track_import(request, result, _("Все провайдеры"), company, bulk=True, staged=True, refresh_path=request.path)
            pending = True
    if manual_refresh:
        return redirect(request.get_full_path())

    import_kinds = {kind for kind in COMBINED_MEDIA if can_import_filmography_work(request, kind)}
    local_ids, external = discovered_company_works(refresh_cards, import_kinds)
    credits = CompanyCredit.objects.filter(company_card__company=company).order_by()
    movies = credits.filter(movie_card__isnull=False).values("movie_card__movie_id")
    shows = credits.filter(show_card__isnull=False).values("show_card__show_id")
    movies = Movie.objects.filter(Q(pk__in=movies) | Q(pk__in=local_ids["movie"])).values("pk")
    shows = TVShow.objects.filter(Q(pk__in=shows) | Q(pk__in=local_ids["show"])).values("pk")
    # У сезонов нет собственных связей с компаниями, поэтому берём сезоны связанных сериалов.
    # Seasons have no company credits of their own, so use seasons from the linked shows.
    seasons = Season.objects.filter(show_id__in=shows).order_by().values("pk")
    works = {"movie": movies, "show": shows, "season": seasons}
    kinds = [(kind, label) for kind, (_section, label) in COMPANY_WORKS.items() if external[kind] or works[kind].exists()]
    available_kinds = dict(kinds)
    combined_kinds = [kind for kind in COMBINED_MEDIA if kind in available_kinds]
    if combined_kinds:
        kinds.insert(0, (COMBINED_KIND, _("Фильмы и сериалы")))
    selected_kind = request.GET.get("kind")
    if selected_kind not in dict(kinds):
        selected_kind = kinds[0][0] if kinds else None

    context = {}
    if selected_kind:
        catalog_page = request.GET.get("catalog_page")
        request.GET = request.GET.copy()
        request.GET.pop("catalog_page", None)
        request.GET["kind"] = selected_kind
        mixed_media = selected_kind == COMBINED_KIND
        catalog_kinds = combined_kinds if mixed_media else (selected_kind,)
        section = "client_filmography" if mixed_media else COMPANY_WORKS[selected_kind][0]
        query = request.GET.copy()
        if catalog_page:
            query["catalog_page"] = catalog_page
        return_query = urlencode({"from_company": f"{request.path}?{query.urlencode()}"})

        def load_rows(company_filter, person_filter, *, include_viewing):
            rows = []
            for kind in catalog_kinds:
                catalog_section, _label = COMPANY_WORKS[kind]
                kind_rows = CATALOGS[catalog_section](
                    request, company_filter, person_filter, include_viewing=include_viewing,
                    item_ids=works[kind], settings=settings,
                )
                for row in kind_rows:
                    row["detail_url"] = f"{row['detail_url']}?{return_query}"
                if (
                    not company_filter.selection and not person_filter.selection and not person_filter.role
                    and request.GET.get("jellyfin") != "yes"
                ):
                    unique = {row["discovered_key"]: row for row in external[kind]}
                    kind_rows.extend(unique.values())
                for row in kind_rows:
                    if mixed_media:
                        row["media_kind_label"] = COMBINED_MEDIA[kind].label
                rows.extend(kind_rows)
            return rows

        context.update(catalog_context(
            request, section, settings, catalog_page, load_rows,
            anchor="#company-works", default_sort="-year", include_release_date=True, mixed_media=mixed_media,
        ))
        add_company_roles(context["series_list"], credits, catalog_kinds)
        context["is_mixed_filmography"] = mixed_media

    template = "client/home.html"
    if selected_kind and catalog_fragment:
        template = "client/catalog_results.html"
    else:
        if detail_fragment:
            template = "client/company_detail.html"
        profiles = []
        for card in cards:
            if not any(card.profile.values()):
                continue
            fields = [
                (label, ", ".join(value) if key == "aliases" else value)
                for key, label in PROFILE_FIELDS.items() if (value := card.profile.get(key))
            ]
            profiles.append({
                "label": card.get_provider_display(), "name": card.name, "fields": fields,
                "description": card.profile.get("description"), "website": card.profile.get("website"),
            })
        media_return = catalog_return_url(request, "from_media", MEDIA_RETURN_LABELS, "media-companies")
        context.update(
            media_return_url=media_return,
            media_return_label=MEDIA_RETURN_LABELS[resolve(urlsplit(media_return).path).url_name] if media_return else "",
            section="client_companies", section_title=company.name, company_detail=True,
            company_refresh_unavailable=unavailable, page_refresh_pending=pending, company_profiles=profiles,
            company_logo=company_logo_image(cards), company_kinds=kinds, selected_company_kind=selected_kind,
        )
    response = render(request, template, context)
    patch_vary_headers(response, ("X-Catalog-Fragment", "X-Media-Detail-Fragment"))
    return response
