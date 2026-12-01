from collections import defaultdict

from django.shortcuts import render
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext as _

from catalog.models import MediaKind, SiteSettings

from .client import CATALOGS, SECTIONS, add_imdb_ratings, add_metacritic_ratings, catalog_context
from .series_filters import CompanyFilter, PersonFilter


MEDIA_CATALOGS = {
    MediaKind.MOVIE: "client_movies",
    MediaKind.TV_SHOW: "client_series",
    MediaKind.SEASON: "client_seasons",
    MediaKind.EPISODE: "client_episodes",
}


def mixed_catalog_items(request, entries, *, include_viewing):
    ids_by_kind = defaultdict(set)
    for entry in entries:
        ids_by_kind[entry["media_kind"]].add(entry["item_id"])
    settings = SiteSettings.get_solo()
    items = {}
    for kind, item_ids in ids_by_kind.items():
        section = MEDIA_CATALOGS[kind]
        rows = CATALOGS[section](
            request, CompanyFilter({}, is_movie=kind == MediaKind.MOVIE), PersonFilter({}, section=section),
            include_viewing=include_viewing, item_ids=item_ids, settings=settings,
        )
        if kind != MediaKind.SEASON:
            add_imdb_ratings(rows)
        if kind in {MediaKind.MOVIE, MediaKind.TV_SHOW}:
            add_metacritic_ratings(rows)
        for row in rows:
            row.update(media_kind_label=MediaKind(kind).label, is_episode=kind == MediaKind.EPISODE)
            items[row["item_id"]] = row
    return items


def catalog_type_context(request, *, include_people=False):
    kind = request.GET.get("type")
    choices = [(None, _("Все медиа") if include_people else _("Все типы")), *(
        (kind, SECTIONS[section]) for kind, section in MEDIA_CATALOGS.items()
    )]
    if include_people:
        choices.insert(2, ("collection", _("Коллекции")))
        choices.extend((("person", _("Люди")), ("franchise", _("Франшизы"))))
    return {
        "selected_media_kind": kind if kind in dict(choices) else None,
        "media_kind_choices": choices,
    }


def render_saved_catalog(request, entries, *, section, title, extra_fields=(), **extra_context):
    type_context = catalog_type_context(request, include_people=section == "client_favorites")
    kind = type_context["selected_media_kind"]
    if kind:
        entries = entries.filter(item__kind=kind)
    entries_by_kind = defaultdict(dict)
    for entry in entries.values("item__kind", "item_id", "added_at", *extra_fields):
        entries_by_kind[entry["item__kind"]][entry["item_id"]] = entry
    settings = SiteSettings.get_solo()

    def load_rows(company_filter, person_filter, *, include_viewing):
        result = []
        for media_kind, item_entries in entries_by_kind.items():
            loader = CATALOGS[MEDIA_CATALOGS[media_kind]]
            rows = loader(
                request, company_filter, person_filter, include_viewing=include_viewing,
                item_ids=item_entries, settings=settings,
            )
            for row in rows:
                entry = item_entries[row["item_id"]]
                row.update(
                    added_at=entry["added_at"],
                    media_kind_label=MediaKind(media_kind).label,
                    is_episode=media_kind == MediaKind.EPISODE,
                    **{field: entry[field] for field in extra_fields},
                )
            result.extend(rows)
        return result

    context = catalog_context(request, section, settings, request.GET.get("catalog_page"), load_rows)
    context.update(
        section=section,
        section_title=title,
        is_mixed_catalog=True,
        filters_active=context["filters_active"] or bool(kind or extra_context.get("selected_priorities")),
        **type_context,
        **extra_context,
    )
    template = "client/catalog_results.html" if request.headers.get("X-Catalog-Fragment") == "1" else "client/home.html"
    response = render(request, template, context)
    patch_vary_headers(response, ("X-Catalog-Fragment",))
    return response
