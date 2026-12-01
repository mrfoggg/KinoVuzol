from calendar import Calendar
from collections import defaultdict
from datetime import date, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Case, OuterRef, Subquery, Value, When, prefetch_related_objects
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.calendar_updates import CALENDAR_ZONE
from catalog.import_notifications import CALENDAR_IDLE_TIMEOUT, SESSION_KEY, calendar_refresh_label, page_refresh_pending, track_import
from catalog.models import (
    EpisodeProviderMetadata, MediaKind, MovieProviderMetadata, SeasonProviderMetadata,
    SiteSettings, TVShowProviderMetadata,
)
from catalog.tasks import refresh_release_calendar

from .client import visible_seasons
from .dashboard import MODELS, ROUTES, card_poster, dashboard_card, dashboard_items
from .movie_detail import prioritized_cards


SOURCES = (
    (MediaKind.MOVIE, MovieProviderMetadata, "movie_id", "release_date"),
    (MediaKind.TV_SHOW, TVShowProviderMetadata, "show_id", "first_air_date"),
    (MediaKind.SEASON, SeasonProviderMetadata, "season_id", "air_date"),
    (MediaKind.EPISODE, EpisodeProviderMetadata, "episode_id", "air_date"),
)


def release_dates(queryset, cards, item_field, date_field, priority, start, end):
    ranks = Case(*[
        When(provider=provider, then=Value(rank)) for rank, provider in enumerate(priority)
    ], default=Value(len(priority)))
    selected_date = cards.objects.filter(
        **{item_field: OuterRef("pk"), f"{date_field}__isnull": False},
    ).order_by(ranks, "provider").values(date_field)[:1]
    return dict(queryset.annotate(calendar_date=Subquery(selected_date)).filter(
        calendar_date__gte=start, calendar_date__lt=end,
    ).values_list("pk", "calendar_date"))


def calendar_days(start, end, settings, language):
    days = defaultdict(list)
    return_url = reverse("client_release_calendar", query={"month": start.isoformat()[:7]})
    for kind, cards, item_field, date_field in SOURCES:
        queryset = MODELS[kind].objects.all()
        if kind == MediaKind.SEASON:
            queryset = visible_seasons(queryset, settings)
        priority = settings.movie_provider_priority if kind == MediaKind.MOVIE else settings.tv_provider_priority
        dates = release_dates(queryset, cards, item_field, date_field, priority, start, end)
        if not dates:
            continue
        items = dashboard_items(kind, dates)
        if kind == MediaKind.EPISODE:
            prefetch_related_objects(list(items.values()), "season__provider_cards__translations")
        for pk, media in items.items():
            day = dates[pk]
            card = dashboard_card(media, kind, settings, language, wide=True, watch_progress=None)
            card["url"] = reverse(ROUTES[kind], args=[pk], query={"from_calendar": return_url})
            grid_image = card["image"]
            if kind == MediaKind.EPISODE:
                season = media.season
                grid_image = card_poster(prioritized_cards(season.provider_cards.all(), priority), language)
                if not grid_image:
                    grid_image = card_poster(prioritized_cards(season.show.provider_cards.all(), priority), language)
            air_at = None
            if (
                kind == MediaKind.EPISODE and settings.calendar_use_tvmaze
                and media.calendar_air_date == day and media.calendar_air_at
            ):
                air_at = timezone.localtime(media.calendar_air_at, CALENDAR_ZONE)
            days[day].append({
                **card, "grid_image": grid_image, "kind": kind.label, "air_at": air_at,
                "is_season": kind == MediaKind.SEASON,
            })
    for cards in days.values():
        cards.sort(key=lambda card: (
            card["air_at"] is None,
            card["air_at"].time() if card["air_at"] else time.max,
            card["title"].casefold(), card["subtitle"], card["url"],
        ))
    return sorted(days.items())


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def release_calendar(request):
    today = timezone.localdate(timezone=CALENDAR_ZONE)
    initial_month = today.replace(day=1)
    try:
        start = date.fromisoformat(f"{request.GET.get('month', '')}-01")
        if not 2 <= start.year <= 9998:
            start = initial_month
    except ValueError:
        start = initial_month
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    previous = (start - timedelta(days=1)).replace(day=1)
    pending = page_refresh_pending(request)
    title = _("Календарь релизов")
    settings = SiteSettings.get_solo()
    if request.method == "POST":
        mode = request.POST.get("refresh_mode", "full")
        tvmaze_only = mode == "tvmaze"
        if not pending and tvmaze_only and not settings.calendar_use_tvmaze:
            messages.error(request, _("Уточнение времени эфира через TVmaze отключено в настройках."))
        elif not pending and mode in {"full", "tvmaze"}:
            try:
                result = refresh_release_calendar.delay(tvmaze_only=True) if tvmaze_only else refresh_release_calendar.delay()
            except (OperationalError, RedisError):
                messages.error(request, _("Не удалось поставить обновление календаря в очередь."))
            else:
                track_import(
                    request, result, "TVmaze" if tvmaze_only else "TMDB / TVDB", title, bulk=True, staged=True,
                    refresh_path=request.path, allow_partial=True, calendar=True,
                )
        return redirect(reverse("client_release_calendar", query={"month": start.isoformat()[:7]}))

    language = (settings.default_metadata_language or request.LANGUAGE_CODE).lower().split("-", 1)[0]
    days = calendar_days(start, end, settings, language)
    releases_by_day = dict(days)
    next_release_day = None if today in releases_by_day else next(
        (day for day, _cards in days if day > today), None,
    )
    weeks = Calendar().monthdatescalendar(start.year, start.month)
    context = {
        "section": "client_release_calendar",
        "section_title": title,
        "show_release_calendar": True,
        "calendar_pending": pending,
        "calendar_use_tvmaze": settings.calendar_use_tvmaze,
        "calendar_refresh_label": next((
            calendar_refresh_label(item["queued_at"] + CALENDAR_IDLE_TIMEOUT)
            for item in request.session.get(SESSION_KEY, {}).values()
            if item.get("refresh_path") == request.path
        ), ""),
        "calendar_today": today,
        "calendar_is_current_month": start == initial_month,
        "calendar_next_release_day": next_release_day,
        "calendar_month": date_format(start, "F Y"),
        "calendar_previous": previous.isoformat()[:7],
        "calendar_next": end.isoformat()[:7],
        "calendar_days": days,
        "calendar_weekdays": weeks[0],
        "calendar_weeks": [
            [(day, day.month == start.month, releases_by_day.get(day, ())) for day in week] for week in weeks
        ],
    }
    template = "client/release_calendar.html" if request.headers.get("X-Media-Detail-Fragment") == "1" else "client/home.html"
    return render(request, template, context)
