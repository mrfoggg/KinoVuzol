from uuid import uuid4

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Max
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from catalog.models import MediaItem, MediaKind, MediaList, MediaListEntry, PersonFavorite, SiteSettings

from .client import catalog_page_links
from .directory import directory_portrait
from .media_group_favorites import GROUP_FAVORITES
from .mixed_catalog import catalog_type_context, render_saved_catalog
from .movie_collections import collection_name


ROUTES = {
    MediaKind.MOVIE: "client_movie_detail", MediaKind.TV_SHOW: "client_series_detail",
    MediaKind.SEASON: "client_season_detail", MediaKind.EPISODE: "client_episode_detail",
}


def list_controls(request, item_id):
    lists = MediaList.objects.filter(user=request.user).order_by("name", "pk")
    selected = set(MediaListEntry.objects.filter(media_list__user=request.user, item_id=item_id)
                   .values_list("media_list__key", flat=True))
    return {
        "list_item_id": item_id,
        "is_favorite": "favorites" in selected,
        "editable_lists": [{"id": entry.pk, "name": entry.name, "selected": entry.key in selected}
                           for entry in lists.exclude(key="favorites")],
    }


def favorite_directory(request, kind):
    if kind == "person":
        favorites = PersonFavorite.objects.filter(user=request.user)
    else:
        model, field, section = GROUP_FAVORITES[kind]
        favorites = model.objects.filter(user=request.user)
    if request.method == "POST":
        entry = request.POST.get("entry", "")
        action = "remove_person" if kind == "person" else "remove_group"
        if request.POST.get("action") == action and entry.isascii() and entry.isdecimal() and len(entry) < 19:
            get_object_or_404(favorites, pk=int(entry)).delete()
        return redirect(reverse("client_favorites", query=request.GET))
    if kind == "person":
        favorites = favorites.select_related("person").prefetch_related("person__provider_cards")
    else:
        favorites = favorites.select_related(field)
    favorites = favorites.order_by("-added_at", "-pk")
    page = Paginator(favorites, 36).get_page(request.GET.get("catalog_page"))
    if kind == "person":
        rows = [{
            "id": favorite.pk,
            "name": favorite.person.name,
            "url": reverse("client_person_detail", args=[favorite.person_id]),
            "photo": directory_portrait(sorted(favorite.person.provider_cards.all(), key=lambda card: card.provider)),
        } for favorite in page]
        empty_message = _("В избранном пока нет людей.")
    else:
        language = (SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE).split("-")[0].lower()
        rows = []
        for favorite in page:
            group = getattr(favorite, field)
            if kind == "collection":
                name = collection_name(group, language)
                photo = group.snapshots.get(language, {}).get("poster") or group.snapshots.get("en", {}).get("poster")
            else:
                name, photo = group.name, group.poster
            rows.append({
                "id": favorite.pk, "name": name, "photo": photo,
                "url": reverse(section, fragment=f"collection-{group.pk}"),
            })
        empty_message = _("В избранном пока нет коллекций.") if kind == "collection" else _("В избранном пока нет франшиз.")
    context = {
        "section": "client_favorites",
        "section_title": _("Избранное"),
        "show_favorite_directory": True,
        **catalog_type_context(request, include_people=True),
        **catalog_page_links(request, page, "catalog_page"),
        "favorite_directory_rows": rows,
        "favorite_directory_empty_message": empty_message,
        "favorite_directory_remove_action": "remove_person" if kind == "person" else "remove_group",
    }
    template = "client/favorite_directory_results.html" if request.headers.get("X-Catalog-Fragment") == "1" else "client/home.html"
    response = render(request, template, context)
    patch_vary_headers(response, ("X-Catalog-Fragment",))
    return response


@login_required(login_url="client_login")
@require_http_methods(["GET", "POST"])
def media_lists(request, list_id=None):
    section = request.resolver_match.url_name
    favorites = section == "client_favorites"
    kind = request.GET.get("type")
    if favorites and (kind == "person" or kind in GROUP_FAVORITES):
        return favorite_directory(request, kind)
    lists = MediaList.objects.filter(user=request.user)
    current = lists.filter(key="favorites").first() if favorites else (
        get_object_or_404(lists.exclude(key="favorites"), pk=list_id) if list_id else None
    )
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create" and not favorites and list_id is None:
            name = request.POST.get("name", "").strip()[:255]
            if name:
                created = lists.create(user=request.user, key=f"local:{uuid4()}", name=name)
                return redirect("client_list_detail", created.pk)
        elif action == "rename" and not favorites:
            target = current
            if target is None:
                target_id = request.POST.get("list_id", "")
                if target_id.isascii() and target_id.isdecimal() and len(target_id) < 19:
                    target = get_object_or_404(lists.exclude(key="favorites"), pk=int(target_id))
            name = request.POST.get("name", "").strip()
            if target and 0 < len(name) <= 255:
                lists.filter(pk=target.pk).update(name=name)
        elif action == "remove" and current:
            entry_id = request.POST.get("entry", "")
            if entry_id.isascii() and entry_id.isdigit() and len(entry_id) < 19:
                get_object_or_404(current.entries, pk=int(entry_id)).delete()
        args = [list_id] if list_id else []
        return redirect(reverse(section, args=args, query=request.GET))

    if favorites or current:
        entries = current.entries.all() if current else MediaListEntry.objects.none()
        return render_saved_catalog(
            request, entries.order_by("rank", "pk").annotate(list_entry_id=F("pk")),
            section=section, title=_("Избранное") if favorites else current.name,
            extra_fields=("list_entry_id", "notes"), is_favorites_catalog=favorites,
            is_custom_list_catalog=not favorites, current_list=current,
        )

    return render(request, "client/home.html", {
        "section": "client_lists",
        "section_title": _("Списки"),
        "show_media_lists": True,
        "media_lists": lists.exclude(key="favorites").order_by("name", "pk"),
    })


@login_required(login_url="client_login")
@require_http_methods(["POST"])
@transaction.atomic
def update_media_list(request, item_id):
    item = get_object_or_404(MediaItem, pk=item_id)
    key = request.POST.get("list")
    lists = MediaList.objects.filter(user=request.user)
    if key == "favorites":
        current, _created = lists.get_or_create(user=request.user, key="favorites")
    else:
        list_id = int(key) if key and key.isascii() and key.isdigit() and len(key) < 19 else None
        current = get_object_or_404(lists, pk=list_id)
    current = lists.select_for_update().get(pk=current.pk)
    if request.POST.get("operation") == "remove":
        current.entries.filter(item=item).delete()
    else:
        rank = (current.entries.aggregate(last=Max("rank"))["last"] or 0) + 1
        current.entries.get_or_create(item=item, defaults={"rank": rank})
    return redirect(ROUTES[item.kind], item_id)
