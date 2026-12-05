from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import BigIntegerField, BooleanField, Exists, F, OuterRef, Subquery, Value
from django.db.models.functions import Least
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_safe

from catalog.models import Episode, JellyfinViewingSummary, MediaKind, MediaListEntry, Season, SiteSettings, ViewingAttempt
from catalog.viewing import released_episodes, season_episode_total

from .client import catalog_page_links
from .mixed_catalog import catalog_type_context, mixed_catalog_items


def inferred_season_events(completed, watched):
    episodes = Episode.objects.filter(season_id=OuterRef("pk"))
    completed_episode = completed.filter(item_id=OuterRef("pk"))
    watched_episode = watched.filter(item_id=OuterRef("pk"))
    candidates = Season.objects.filter(Exists(episodes)).filter(
        ~Exists(episodes.filter(~Exists(completed_episode), ~Exists(watched_episode))),
        ~Exists(completed.filter(item_id=OuterRef("pk")).exclude(is_rewatch=True)),
        ~Exists(watched.filter(item_id=OuterRef("pk"))),
    ).prefetch_related("episodes__provider_cards", "provider_cards")
    priority = SiteSettings.get_solo().tv_provider_priority
    # Используем те же правила полноты сезона, что и при расчёте статуса просмотра.
    # Apply the same season completeness rules as the viewing status calculation.
    season_ids = [
        season.pk for season in candidates
        if len(released_episodes(season.episodes.all(), priority)) == season_episode_total(season)
    ]
    first_attempt = completed_episode.exclude(is_rewatch=True).order_by(
        F("ended_at").asc(nulls_last=True),
    )
    first_jellyfin = watched_episode.filter(~Exists(completed.filter(
        item_id=OuterRef("item_id"), ended_at=OuterRef("last_played_at"), is_rewatch=True,
    ))).order_by(
        F("last_played_at").asc(nulls_last=True),
    )
    # Первый проход заканчивается в дату самого позднего из первых просмотров эпизодов.
    # The first pass ends at the latest of the episodes' first viewing dates.
    first_dates = episodes.annotate(first_date=Least(
        Subquery(first_attempt.values("ended_at")[:1]),
        Subquery(first_jellyfin.values("last_played_at")[:1]),
    )).order_by(F("first_date").desc(nulls_first=True))
    return Season.objects.filter(pk__in=season_ids).annotate(
        watched_at=Subquery(first_dates.values("first_date")[:1]),
        rewatch=Value(False, output_field=BooleanField()),
        event_id=Value(0, output_field=BigIntegerField()), media_kind=F("item__kind"),
    ).values("item_id", "watched_at", "event_id", "media_kind", "rewatch")


def viewing_events(user, *, kind=None):
    completed = ViewingAttempt.objects.filter(user=user, result=ViewingAttempt.Result.COMPLETE).order_by()
    watched = JellyfinViewingSummary.objects.filter(user=user).exclude(played=False, play_count=0)
    inferred = inferred_season_events(completed, watched) if kind in (None, MediaKind.SEASON) else None
    if kind:
        completed = completed.filter(item__kind=kind)
        watched = watched.filter(item__kind=kind)

    attempts = completed.annotate(
        watched_at=F("ended_at"), event_id=F("pk"), media_kind=F("item__kind"), rewatch=F("is_rewatch"),
    ).values("item_id", "watched_at", "event_id", "media_kind", "rewatch")

    # Сводка Jellyfin хранит последнюю дату, поэтому показываем одну запись на медиа.
    # Если эта дата уже есть среди завершённых попыток, используем запись попытки.
    # Jellyfin stores the latest date, so show one summary entry per media item.
    # If a completed attempt already has that date, use the attempt entry.
    latest = watched.filter(item_id=OuterRef("item_id")).order_by(
        F("last_played_at").desc(nulls_last=True), "-pk",
    )
    summaries = watched.filter(pk=Subquery(latest.values("pk")[:1])).filter(~Exists(completed.filter(
        item_id=OuterRef("item_id"), ended_at=OuterRef("last_played_at"),
    ))).order_by().annotate(
        watched_at=F("last_played_at"), event_id=Value(0, output_field=BigIntegerField()), media_kind=F("item__kind"),
        rewatch=Value(False, output_field=BooleanField()),
    ).values("item_id", "watched_at", "event_id", "media_kind", "rewatch")
    sources = (summaries, inferred) if inferred is not None else (summaries,)
    return attempts.union(*sources, all=True).order_by(
        F("watched_at").desc(nulls_last=True), "-event_id", "item_id",
    )


def history_rows(request, events):
    items = mixed_catalog_items(request, events, include_viewing=False)
    favorites = set(MediaListEntry.objects.filter(
        media_list__user=request.user, media_list__key="favorites", item_id__in=items,
    ).values_list("item_id", flat=True))
    rows = [
        dict(items[event["item_id"]], watched_at=event["watched_at"], is_rewatch=event["rewatch"],
             watch_progress={"value": 100, "max": 100},
             is_favorite=event["item_id"] in favorites)
        for event in events if event["item_id"] in items
    ]
    return rows


@login_required(login_url="client_login")
@require_safe
def viewing_history(request):
    type_context = catalog_type_context(request)
    selected_kind = type_context["selected_media_kind"]
    page = Paginator(viewing_events(request.user, kind=selected_kind), 36).get_page(request.GET.get("catalog_page"))
    events = list(page.object_list)
    view = request.GET.get("view")
    context = {
        "section": "client_history",
        "section_title": _("История просмотров"),
        "is_viewing_history": True,
        "is_mixed_catalog": True,
        "include_tmdb": True,
        **type_context,
        "series_view": view if view in {"list", "table"} else "grid",
        "series_list": history_rows(request, events) if events else [],
        **catalog_page_links(request, page, "catalog_page"),
    }
    template = "client/catalog_results.html" if request.headers.get("X-Catalog-Fragment") == "1" else "client/home.html"
    return render(request, template, context)
