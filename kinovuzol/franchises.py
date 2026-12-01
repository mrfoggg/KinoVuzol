from collections import defaultdict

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

from catalog.franchises import franchise_local_items
from catalog.import_notifications import page_refresh_pending, track_import
from catalog.models import CompanyCredit, MediaFranchise, MediaKind, MetadataProvider, Movie, SiteSettings, TVShow
from catalog.tasks import refresh_franchises

from .client import local_media_titles, media_group_navigation
from .filmography_open import IMPORTABLE_WORKS, can_import_filmography_work, open_local_work


def franchise_groups(request):
    franchises = list(MediaFranchise.objects.all())
    favorite_ids = set(request.user.mediafranchisefavorite_set.values_list("franchise_id", flat=True))
    local = franchise_local_items([
        member for franchise in franchises for member in franchise.members
    ])
    movie_ids = [item_id for (kind, _), item_id in local.items() if kind == "movie"]
    show_ids = [item_id for (kind, _), item_id in local.items() if kind == "show"]
    language = (SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE).lower().split("-", 1)[0]
    titles = {
        "movie": local_media_titles(Movie, movie_ids, language),
        "show": local_media_titles(TVShow, show_ids, language),
    }
    companies_by_work = defaultdict(dict)
    credits = CompanyCredit.objects.filter(
        Q(movie_card__movie_id__in=movie_ids) | Q(show_card__show_id__in=show_ids)
    ).values_list(
        "movie_card__movie_id", "show_card__show_id", "company_card__company_id", "company_card__company__name"
    ).distinct()
    for movie_id, show_id, company_id, name in credits:
        work = ("movie", movie_id) if movie_id else ("show", show_id)
        companies_by_work[work][company_id] = name
    can_open = {kind: can_import_filmography_work(request, kind) for kind in IMPORTABLE_WORKS}
    url = reverse("client_franchises")
    groups = []
    for franchise in franchises:
        movies = []
        companies = {}
        has_local = False
        for member in franchise.members:
            kind = member["kind"]
            item_id = local.get((kind, member["id"]))
            has_local |= item_id is not None
            companies.update(companies_by_work.get((kind, item_id), {}))
            movies.append({
                **member, "can_open": can_open[kind],
                "title": titles[kind].get(item_id) or member["title"],
                "kind_label": MediaKind.MOVIE.label if kind == "movie" else MediaKind.TV_SHOW.label,
                "detail_url": reverse(IMPORTABLE_WORKS[kind][2], args=[item_id], query={"from_franchise": url}) if item_id else "",
            })
        if has_local or franchise.pk in favorite_ids:
            groups.append({
                "id": franchise.pk, "name": franchise.name, "poster": franchise.poster, "movies": movies,
                "is_favorite": franchise.pk in favorite_ids,
                "companies": [
                    {"name": name, "url": reverse("client_company_detail", args=[company_id])}
                    for company_id, name in sorted(companies.items(), key=lambda pair: (pair[1].casefold(), pair[0]))
                ],
            })
    return sorted(groups, key=lambda group: (group["name"].casefold(), group["id"]))


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def franchises(request):
    url = reverse("client_franchises")
    title = _("Франшизы")
    pending = page_refresh_pending(request)
    can_refresh = request.user.has_perm("catalog.change_movie") or request.user.has_perm("catalog.change_tvshow")
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "open_franchise_member":
            group_id = request.POST.get("collection_id", "")
            external_id = request.POST.get("movie_id", "")
            kind = request.POST.get("kind", "")
            if not group_id.isascii() or not group_id.isdecimal() or len(group_id) > 10 or kind not in IMPORTABLE_WORKS:
                raise Http404
            group = get_object_or_404(MediaFranchise, pk=int(group_id))
            member = next((
                row for row in group.members if row["kind"] == kind and str(row["id"]) == external_id
            ), None)
            if member is None:
                raise Http404
            language = (SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE).lower().split("-")[0]
            return open_local_work(
                request, kind=kind, provider=MetadataProvider.TVDB, external_id=external_id, title=member["title"],
                language=language, return_parameter="from_franchise", return_url=url,
            )
        if action != "refresh_franchises" or not can_refresh:
            raise PermissionDenied
        if not pending:
            try:
                result = refresh_franchises.delay()
            except (OperationalError, RedisError):
                messages.error(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."))
            else:
                track_import(request, result, "TheTVDB", title, bulk=True, staged=True, refresh_path=request.path)
        return redirect(url)

    groups = franchise_groups(request)
    fragment = request.headers.get("X-Media-Detail-Fragment") == "1"
    response = render(request, "client/franchises.html" if fragment else "client/home.html", {
        "section": "client_franchises",
        "section_title": title,
        "franchises": groups,
        "catalog_group_links": media_group_navigation(groups),
        "franchises_pending": pending,
        "can_refresh_franchises": can_refresh,
    })
    patch_vary_headers(response, ("X-Media-Detail-Fragment",))
    return response
