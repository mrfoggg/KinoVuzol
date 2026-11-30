from django.shortcuts import redirect

from catalog.models import CatalogSortPreference

from .series_sorting import sort_columns, sort_ordering


SORT_ACTIONS = {"save_catalog_sort", "reset_catalog_sort"}
DATE_SECTIONS = {"client_movies", "client_series", "client_seasons"}
WITHOUT_TMDB = {"client_seasons", "client_episodes"}


def sort_preference_scope(section, *, filmography=False):
    return "client_filmography" if filmography else section


def sort_preference_view(request, section, *, filmography=False):
    scope = sort_preference_scope(section, filmography=filmography)
    saved = CatalogSortPreference.objects.filter(user=request.user, section=scope).values_list(
        "sort", flat=True,
    ).first()
    columns = sort_columns(
        include_tmdb=section not in WITHOUT_TMDB,
        include_release_date=filmography or section in DATE_SECTIONS,
        include_added_at=True,
    )
    default = "-year" if filmography else "title"
    current = ",".join(sort_ordering(request.GET.get("sort", saved or ""), columns, default).values())
    preferred = ",".join(sort_ordering(saved or "", columns, default).values())
    return current, {
        "can_save_catalog_sort": current != preferred,
        "can_reset_catalog_sort": bool(saved or current != default),
        "using_saved_catalog_sort": bool(saved and current == preferred and preferred != default),
    }


def save_catalog_sort(request, section, *, filmography=False):
    scope = sort_preference_scope(section, filmography=filmography)
    preferences = CatalogSortPreference.objects.filter(user=request.user, section=scope)
    if request.POST.get("action") == "reset_catalog_sort":
        preferences.delete()
    else:
        current, _ = sort_preference_view(request, section, filmography=filmography)
        default = "-year" if filmography else "title"
        if current == default:
            preferences.delete()
        else:
            CatalogSortPreference.objects.update_or_create(user=request.user, section=scope, defaults={"sort": current})
    query = request.GET.copy()
    for name in ("sort", "catalog_page", "movie_page", "show_page", "season_page", "episode_page"):
        query.pop(name, None)
    suffix = f"?{query.urlencode()}" if query else ""
    return redirect(request.path + suffix + ("#filmography-title" if filmography else ""))
