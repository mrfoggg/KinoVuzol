from urllib.parse import quote, urlencode
from uuid import UUID

from integrations.jellyfin_import import JellyfinImportError
from integrations.jellyfin_webhook import LIBRARY_EVENTS, PLAYBACK_EVENTS
from integrations.jellyfin_viewing import jellyfin_profiles
from integrations.models import jellyfin_item_url

from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Exists, IntegerField, OuterRef, Prefetch, Subquery, TextField, Value, When
from django.db.models.functions import Coalesce, Lower
from django.db.models.lookups import Exact
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.formats import localize
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST, require_http_methods
from django.views.decorators.debug import sensitive_post_parameters
from django.utils.decorators import method_decorator
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError
from solo.admin import SingletonModelAdmin
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.decorators import action
from unfold.forms import BaseDialogForm
from unfold.sections import TemplateSection
from unfold.views import ChangeList
from unfold.widgets import UnfoldAdminBigIntegerFieldWidget, UnfoldAdminSelectWidget

from kinovuzol.languages import LANGUAGES, TMDB_LANGUAGES
from kinovuzol.client import individual_viewing_summaries
from kinovuzol.media_lists import ROUTES

from .imdb_admin import IMDbSearchAdminMixin
from .imdb_seasons import season_imdb_averages
from .tmdb_seasons import season_tmdb_ratings
from .imdb_ids import imdb_link, normalize_imdb_id
from .landscape_images import supports_image_language
from .models import (
    Company, CompanyCredit, IMDbRating, JellyfinCard, JellyfinWebhookConnection, JellyfinWebhookLog, MetacriticRating,
    Episode, EpisodeProviderMetadata, MediaItem, MediaKind, MetadataProvider, Movie, MovieProviderMetadata, ProviderCardHistory,
    Season, SeasonProviderMetadata, SiteSettings,
    TVShow, TVShowProviderMetadata, UserRating, ViewingStatus,
)
from .episode_import import import_tmdb_episodes, import_tvdb_episodes, refresh_episode
from .import_notifications import track_import
from .credential_forms import SiteSettingsForm
from .credit_import import credit_summary, import_tmdb_credits, import_tvdb_credits
from .media_import import (
    import_tmdb_movie, import_tmdb_tv_show, refresh_tmdb_movie, refresh_tmdb_tv_show,
)
from . import company_admin, people_admin, schedule_admin
from .omdb import OMDbError, refresh_omdb_ratings
from .provider_credentials import ProviderCredentialsError
from .imdb_provider_link import link_provider_by_imdb, linked_imdb_id
from .provider_relink import RelinkError, fetch_card, replace_card
from .rating_forms import UserRatingForm, display_rating, rating_limits
from .season_import import import_tmdb_seasons, import_tvdb_seasons, refresh_tmdb_season, refresh_tvdb_season
from .tasks import (
    enqueue_season_import, enqueue_series_import, queue_movie_imports,
    queue_provider_series_imports, queue_all_media_updates, refresh_series_omdb_ratings, refresh_jellyfin_library, refresh_jellyfin_viewing, queue_hierarchy_imports, rebuild_imdb_search_index, refresh_imdb_ratings,
)
from .tmdb import TMDBSearchError, get_movie, get_tv_show, search_movies, search_tv_shows
from .tvdb import LANGUAGE_CODES as TVDB_LANGUAGE_CODES
from .tvdb import TVDBError, artwork_url, get_series, search_movies as search_tvdb_movies, search_series
from .tvdb import get_movie as get_tvdb_movie
from .tvdb_import import create_tvdb_series, import_tvdb_movie, import_tvdb_series
from .widgets import ProviderPriorityWidget
from .viewing_admin import ViewingAdminMixin
from .viewing import series_viewing_summaries, viewing_state


@admin.register(JellyfinWebhookConnection)
class JellyfinWebhookConnectionAdmin(ModelAdmin):
    list_display = ("user", "profile_id")

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("user", "profile_id")
        return self.get_readonly_fields(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()

        # Django повторно получает поля при построении и отрисовке формы и сравнивает функции по идентичности.
        # Django retrieves fields again when building and rendering the form and compares callables by identity.
        if not hasattr(request, "_jellyfin_webhook_url_display"):
            @admin.display(description=gettext_lazy("URL webhook Jellyfin"))
            def webhook_url(connection):
                return request.build_absolute_uri(reverse("jellyfin_webhook", kwargs={"token": connection.token}))

            request._jellyfin_webhook_url_display = webhook_url
        return ("user", "profile_id", request._jellyfin_webhook_url_display)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "profile_id" in form.base_fields:
            try:
                profiles = jellyfin_profiles(SiteSettings.get_solo())
                help_text = ""
            except JellyfinImportError as error:
                profiles = []
                help_text = str(error)
            form.base_fields["profile_id"] = forms.TypedChoiceField(
                label=_("Профиль Jellyfin"), choices=[("", "---------"), *profiles],
                coerce=UUID, help_text=help_text,
            )
            form.base_fields["user"].queryset = get_user_model().objects.filter(is_active=True)
            form.base_fields["user"].initial = request.user.pk
        return form


def metadata_language(request):
    return SiteSettings.get_solo().default_metadata_language or request.LANGUAGE_CODE


def tv_cards_by_priority(relation):
    return cards_by_priority(
        relation, TVShowProviderMetadata, SiteSettings.get_solo().tv_provider_priority
    )


def ordered_provider_cards(card_model, priority):
    # Карточки вне списка идут после указанных провайдеров и остаются запасным источником.
    # Cards outside the priority list come last and remain available as fallback sources.
    cards = card_model.objects.order_by("provider", "pk")
    if priority:
        rank = Case(
            *(When(provider=provider, then=Value(index)) for index, provider in enumerate(priority)),
            default=Value(len(priority)),
            output_field=IntegerField(),
        )
        cards = cards.order_by(rank, "provider", "pk")
    return cards


def cards_by_priority(relation, card_model, priority):
    cards = ordered_provider_cards(card_model, priority).prefetch_related("translations")
    return Prefetch(relation, queryset=cards)


def translated_card_title(cards):
    language = get_language()
    fallback = None
    for card in cards:
        translations = {
            entry.language: entry.title for entry in card.translations.all() if entry.title
        }
        title = translations.get(language)
        if title:
            return title
        fallback = fallback or translations.get("en")
    return fallback


class MediaClientLinkAdminMixin:
    client_kind = None
    view_on_site = False
    change_form_outer_before_template = "admin/catalog/media/jellyfin_link.html"

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None and not context.get("is_popup"):
            kind = self.client_kind or obj.kind
            if self.client_kind is not None or getattr(obj, kind, None) is not None:
                context["client_media_url"] = reverse(ROUTES[kind], args=[obj.pk])
            cards = list(JellyfinCard.objects.filter(item_id=obj.pk).order_by("pk"))
            if cards:
                base_url = SiteSettings.get_solo().jellyfin_base_url
                can_change = self.has_change_permission(request, obj)
                route = f"admin:catalog_{self.model._meta.model_name}_unlink_jellyfin"
                context["jellyfin_links"] = [
                    {
                        "card": card,
                        "url": jellyfin_item_url(base_url, card.pk),
                        "unlink_url": reverse(route, args=[obj.pk, card.pk]) if can_change else "",
                    }
                    for card in cards
                ]
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_urls(self):
        return [
            path(
                "<uuid:object_id>/jellyfin/<uuid:external_id>/unlink/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.unlink_jellyfin)),
                name=f"catalog_{self.model._meta.model_name}_unlink_jellyfin",
            ),
            *super().get_urls(),
        ]

    def unlink_jellyfin(self, request, object_id, external_id):
        obj = self.get_object(request, str(object_id))
        if obj is None:
            raise Http404
        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        cards = JellyfinCard.objects.filter(item_id=obj.pk)
        change_url = reverse(f"admin:catalog_{self.model._meta.model_name}_change", args=[obj.pk])
        if request.method == "POST":
            with transaction.atomic():
                card = get_object_or_404(cards.select_for_update(), pk=external_id)
                card.delete()
            self.message_user(request, _("Привязка к Jellyfin удалена."), messages.SUCCESS)
            return redirect(change_url)
        return TemplateResponse(request, "admin/catalog/media/unlink_jellyfin.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "original": obj,
            "card": get_object_or_404(cards, pk=external_id),
            "title": _("Удалить привязку к Jellyfin"),
            "change_url": change_url,
        })


class MediaJellyfinFilter(admin.SimpleListFilter):
    title = gettext_lazy("Привязка к Jellyfin")
    parameter_name = "jellyfin"

    def lookups(self, request, model_admin):
        return (("yes", _("Есть привязка к Jellyfin")), ("no", _("Нет привязки к Jellyfin")))

    def queryset(self, request, queryset):
        linked = Exists(JellyfinCard.objects.filter(item_id=OuterRef("pk")))
        if self.value() == "yes":
            return queryset.filter(linked)
        if self.value() == "no":
            return queryset.filter(~linked)
        return queryset


class MediaViewingStatusFilter(admin.SimpleListFilter):
    title = gettext_lazy("Статус просмотра")
    parameter_name = "viewing_status"

    def lookups(self, request, model_admin):
        return ViewingStatus.choices

    def queryset(self, request, queryset):
        status = self.value()
        if status not in ViewingStatus.values:
            return queryset

        item_ids = {kind: [] for kind in MediaKind.values}
        kind_field = "kind" if queryset.model is MediaItem else "item__kind"
        for item_id, kind in queryset.order_by().values_list("pk", kind_field):
            item_ids[kind].append(item_id)
        summaries = individual_viewing_summaries(
            request.user, item_ids[MediaKind.MOVIE] + item_ids[MediaKind.EPISODE],
        )
        if item_ids[MediaKind.TV_SHOW]:
            cards = {
                show.pk: list(show.provider_cards.all())
                for show in TVShow.objects.filter(pk__in=item_ids[MediaKind.TV_SHOW]).prefetch_related(
                    tv_cards_by_priority("provider_cards"),
                )
            }
            summaries.update(series_viewing_summaries(request.user, cards, SiteSettings.get_solo().tv_provider_priority))
        matches = [item_id for item_id, summary in summaries.items() if status in {summary["status_code"], summary["rewatch_status_code"]}]
        # Статус сезона учитывает доступные эпизоды и состояние сериала, как на клиентской странице.
        # Season status accounts for available episodes and the series state, as on the client page.
        seasons = Season.objects.filter(pk__in=item_ids[MediaKind.SEASON]).select_related("show").prefetch_related(
            tv_cards_by_priority("show__provider_cards"),
        )
        for season in seasons:
            state = viewing_state(request.user, season)
            if status in {state["status_code"], state["rewatch_status_code"]}:
                matches.append(season.pk)
        return queryset.filter(pk__in=matches)


MEDIA_LIST_FILTERS = (MediaJellyfinFilter, MediaViewingStatusFilter)


@admin.register(MediaItem)
class MediaItemAdmin(MediaClientLinkAdminMixin, ModelAdmin):
    list_display = ("display_title", "kind", "id")
    list_filter = ("kind", *MEDIA_LIST_FILTERS)
    list_select_related = ("tv_show", "movie")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            tv_cards_by_priority("tv_show__provider_cards"),
            cards_by_priority(
                "movie__provider_cards", MovieProviderMetadata, SiteSettings.get_solo().movie_provider_priority
            ),
        )

    @admin.display(description=gettext_lazy("Название"))
    def display_title(self, item):
        return str(item)


def landscape_gallery(card):
    images = []
    types = {"backdrop": _("Фон TMDB"), "background": _("Фон TheTVDB")}
    provider_codes = TVDB_LANGUAGE_CODES if card.provider == MetadataProvider.TVDB else None
    for image in card.landscape_images:
        language = image.get("language")
        if not supports_image_language(language, provider_codes=provider_codes):
            continue
        url = image["url"]
        image_type = image["type"]
        text = image.get("includes_text")
        score = image.get("rating")
        images.append({
            "url": url,
            "thumbnail": image.get("thumbnail_url") or url.replace(
                "https://image.tmdb.org/t/p/original/", "https://image.tmdb.org/t/p/w300/", 1,
            ),
            "type": image_type,
            "type_label": types.get(image_type, _("Неизвестно")),
            "text": "yes" if text is True else "no" if text is False else "unknown",
            "language": language,
            "rating": score if type(score) in (int, float) else None,
        })
    images.sort(key=lambda image: image["rating"] if image["rating"] is not None else float("-inf"), reverse=True)
    return images, {image["type"]: image["type_label"] for image in images}


def provider_poster_gallery(card):
    tmdb_prefix = "https://image.tmdb.org/t/p/original/"
    posters = {}
    for record in card.poster_images:
        if not isinstance(record, dict) or not isinstance(url := record.get("url"), str):
            continue
        if card.provider == MetadataProvider.TMDB and url.startswith(tmdb_prefix):
            thumbnail = url.replace(tmdb_prefix, "https://image.tmdb.org/t/p/w154/", 1)
        elif artwork_url(url):
            thumbnail = artwork_url(record.get("thumbnail_url")) or url
        else:
            continue
        posters[url] = {"url": url, "thumbnail": thumbnail, "language": record.get("language")}

    if card.provider == MetadataProvider.TMDB:
        for entry in card.translations.all():
            if entry.poster_path.startswith("/"):
                path = quote(entry.poster_path.lstrip("/"))
                url = tmdb_prefix + path
                posters.setdefault(url, {
                    "url": url, "thumbnail": f"https://image.tmdb.org/t/p/w154/{path}", "language": entry.language,
                })
    elif url := artwork_url(card.poster_url):
        posters.setdefault(url, {"url": url, "thumbnail": url})
    return list(posters.values())


class LandscapeGalleryFilters(forms.Form):
    image_type = forms.ChoiceField(
        label=gettext_lazy("Тип изображения"),
        required=False,
        widget=UnfoldAdminSelectWidget(attrs={"x-model": "type", "class": "dark:scheme-dark"}),
    )
    image_text = forms.ChoiceField(
        label=gettext_lazy("Текст на изображении"),
        required=False,
        choices=[
            ("", gettext_lazy("Все изображения")),
            ("yes", gettext_lazy("С текстом")),
            ("no", gettext_lazy("Без текста")),
            ("unknown", gettext_lazy("Неизвестно")),
        ],
        widget=UnfoldAdminSelectWidget(attrs={"x-model": "text", "class": "dark:scheme-dark"}),
    )

    def __init__(self, image_types, *, prefix):
        super().__init__(prefix=prefix)
        self.fields["image_type"].choices = [("", _("Все типы")), *image_types.items()]


class TVShowProviderMetadataInline(StackedInline):
    model = TVShowProviderMetadata
    show_genres = True
    show_poster = True
    can_delete_provider_images = False
    fields = readonly_fields = (
        "provider", "external_id", "imdb", "original_title", "original_language",
        "first_air_date", "status", "last_air_date", "season_count", "episode_count",
        "vote_average", "vote_count", "poster_gallery",
        "saved_translations",
    )
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("translations")

    @admin.display(description=gettext_lazy("IMDb ID"))
    def imdb(self, card):
        return imdb_link(card)

    @admin.display(description=gettext_lazy("Варианты постера"))
    def poster_gallery(self, card):
        return render_to_string(
            "admin/catalog/media/poster_gallery.html", {"images": provider_poster_gallery(card)},
        )

    @admin.display(description=gettext_lazy("Переводы карточки"))
    def saved_translations(self, card):
        current_language = get_language()
        translations = sorted(
            card.translations.all(),
            key=lambda entry: (entry.language != current_language, entry.language),
        )
        images, image_types = landscape_gallery(card)
        logos = [logo.copy() for logo in getattr(card, "logo_images", [])]
        delete_url = self.image_delete_links(card, images, "delete_landscape_images")
        delete_logos_url = self.image_delete_links(card, logos, "delete_logos")

        return render_to_string(
            "admin/catalog/media/provider_translations.html",
            {
                "translations": translations,
                "is_tmdb": card.provider == TVShowProviderMetadata.Provider.TMDB,
                "show_genres": self.show_genres,
                "show_poster": self.show_poster,
                "provider_poster": artwork_url(getattr(card, "poster_url", "")),
                "landscape_images": images,
                "logo_images": logos,
                "delete_logos_url": delete_logos_url,
                "delete_landscape_images_url": delete_url,
                "landscape_filters": LandscapeGalleryFilters(
                    image_types, prefix=f"landscape-{card._meta.model_name}-{card.pk}",
                ) if images else None,
                "tvdb_source": getattr(card, "source_url", "") or (
                    "https://www.thetvdb.com/" if card.provider == MetadataProvider.TVDB else ""
                ),
            },
        )


    def image_delete_links(self, card, images, route):
        if not images or not self.can_delete_provider_images:
            return ""
        owner = self.parent_model._meta.model_name
        delete_url = reverse(f"admin:catalog_{owner}_{route}", args=[card.pk])
        for image in images:
            image["delete_url"] = f"{delete_url}?{urlencode({'image': image['url']})}"
        return delete_url


class MovieProviderMetadataInline(TVShowProviderMetadataInline):
    model = MovieProviderMetadata
    fields = readonly_fields = (
        "provider", "external_id", "imdb", "original_title", "original_language",
        "release_date", "runtime", "budget", "box_office", "vote_average", "vote_count", "saved_translations",
    )


class SeasonProviderMetadataInline(TVShowProviderMetadataInline):
    model = SeasonProviderMetadata
    show_genres = False
    fields = readonly_fields = (
        "provider", "external_id", "air_date", "episode_count", "poster_gallery", "saved_translations",
    )


class SeasonInline(TabularInline):
    model = Season
    fields = readonly_fields = ("number",)
    show_change_link = True
    ordering = ("number",)
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        # Сезоны и эпизоды здесь только для просмотра. Изменения сохраняются в их карточках.
        # Seasons and episodes are read-only here. Edit them on their own pages.
        return False


class ProviderTitlesMixin:
    @staticmethod
    def title_for_provider(obj, provider):
        cards = (card for card in obj.provider_cards.all() if card.provider == provider)
        return translated_card_title(cards)

    @admin.display(description=gettext_lazy("Название TMDB"))
    def tmdb_title(self, obj):
        return self.title_for_provider(obj, MetadataProvider.TMDB)

    @admin.display(description=gettext_lazy("Название TheTVDB"))
    def tvdb_title(self, obj):
        return self.title_for_provider(obj, MetadataProvider.TVDB)


class EpisodeInline(ProviderTitlesMixin, SeasonInline):
    model = Episode
    fields = readonly_fields = ("number", "tmdb_title", "tvdb_title")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("provider_cards__translations")


class SeasonWithEpisodesInline(ProviderTitlesMixin, SeasonInline):
    inlines = [EpisodeInline]
    fields = readonly_fields = ("number", "tmdb_title", "tvdb_title", "poster_gallery")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("provider_cards__translations")

    @admin.display(description=gettext_lazy("Варианты постера"))
    def poster_gallery(self, season):
        return render_to_string("admin/catalog/media/season_poster_galleries.html", {
            "galleries": [
                (card.get_provider_display(), images)
                for card in season.provider_cards.all()
                if (images := provider_poster_gallery(card))
            ],
        })


class MediaCompaniesAdminMixin:
    change_form_template = "admin/catalog/media/change_form.html"

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None:
            if isinstance(obj, Movie):
                credits = CompanyCredit.objects.filter(movie_card__movie=obj)
            else:
                show_id = obj.show_id if isinstance(obj, Season) else obj.pk
                credits = CompanyCredit.objects.filter(show_card__show_id=show_id)
            company_admin_instance = self.admin_site._registry[Company]
            rows = []
            for credit in credits.select_related("company_card__company").order_by(
                "company_card__name", "company_card__provider", "role", "pk",
            ):
                card = credit.company_card
                url = ""
                if company_admin_instance.has_view_or_change_permission(request, card.company):
                    url = reverse(f"{self.admin_site.name}:catalog_company_change", args=[card.company_id])
                rows.append({
                    "name": card.name,
                    "role": credit.source_type if credit.role == CompanyCredit.Role.UNKNOWN and credit.source_type
                    else credit.get_role_display(),
                    "provider": card.get_provider_display(),
                    "url": url,
                })
            context.update(media_company_rows=rows, companies_from_show=isinstance(obj, Season))
        return super().render_change_form(request, context, add, change, form_url, obj)


class CreditsAdminMixin:
    def has_show_credits_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return media is not None and self.has_view_or_change_permission(request, media)

    @action(description=gettext_lazy("Титры"), permissions=["show_credits"], url_path="credits", icon="groups")
    def show_credits(self, request, object_id):
        media = get_object_or_404(self.get_queryset(request), pk=object_id)
        providers = {}
        if self.has_change_permission(request, media):
            for card in media.provider_cards.all():
                if card.provider == MetadataProvider.TMDB or (
                    card.provider == MetadataProvider.TVDB and isinstance(media, (Movie, TVShow, Episode))
                ):
                    providers[card.provider] = card

        if request.method == "POST":
            provider = request.POST.get("provider", MetadataProvider.TMDB)
            card = providers.get(provider)
            if card is None:
                raise PermissionDenied
            try:
                if provider == MetadataProvider.TVDB:
                    import_tvdb_credits(media, card)
                else:
                    import_tmdb_credits(media, card)
            except (TMDBSearchError, TVDBError) as error:
                self.message_user(request, str(error), messages.ERROR)
            else:
                message = _("Титры TheTVDB обновлены.") if provider == MetadataProvider.TVDB else _("Титры TMDB обновлены.")
                self.message_user(request, message, messages.SUCCESS)
            return redirect(request.get_full_path())
        is_summary = isinstance(media, (Season, TVShow))
        columns = {
            "name": (_("Имя"), lambda row: row["person"].name.casefold()),
            "role": (_("Роль"), lambda row: (row["role"].casefold(), row["department"].casefold())),
            "provider": (_("Провайдер"), lambda row: tuple(row["providers"])),
        }
        if is_summary:
            columns["episodes"] = (_("Эпизоды с этой ролью"), lambda row: len(row["episodes"]))
        sort = request.GET.get("sort", "")
        active = sort.removeprefix("-")
        descending = sort.startswith("-")
        role_labels = {"crew": _("Съёмочная группа"), "cast": _("Актёры")}
        selected_roles = role_labels.keys() & request.GET.get("roles", "crew,cast").split(",")
        role_filters = [
            {
                "label": label,
                "pressed": role in selected_roles,
                "value": ",".join(key for key in role_labels if key in (selected_roles ^ {role})),
            }
            for role, label in role_labels.items()
        ]
        all_credits = credit_summary(media)
        credits = [row for row in all_credits if row["role_type"] in selected_roles]
        if active in columns:
            credits = sorted(credits, key=columns[active][1], reverse=descending)
        photos = {}
        for row in credits:
            person = row["person"]
            if person.pk not in photos:
                photos[person.pk] = people_admin.person_thumbnail(person)
            row["photo"] = photos[person.pk]
        headers = [
            {
                "label": label,
                "sort": f"-{key}" if key == active and not descending else key,
                "direction": ("descending" if descending else "ascending") if key == active else "",
            }
            for key, (label, sort_key) in columns.items()
        ]
        change_url = reverse(f"admin:catalog_{self.model._meta.model_name}_change", args=[media.pk])
        return TemplateResponse(request, "admin/catalog/media/credits.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Титры"),
            "media": media,
            "change_url": change_url,
            "can_import_tmdb": MetadataProvider.TMDB in providers,
            "can_import_tvdb": MetadataProvider.TVDB in providers,
            "credits": credits,
            "has_credits": bool(all_credits),
            "role_filters": role_filters,
            "sort": sort if active in columns else "",
            "headers": headers,
            "is_summary": is_summary,
        })


class TVDBEpisodeForm(BaseDialogForm):
    external_id = forms.IntegerField(
        label="TheTVDB ID", min_value=1, max_value=9223372036854775807,
        widget=UnfoldAdminBigIntegerFieldWidget,
    )


class LandscapeImagesAdminMixin:
    def get_inline_instances(self, request, obj=None):
        inlines = super().get_inline_instances(request, obj)
        if obj is not None and self.has_change_permission(request, obj):
            for inline in inlines:
                if isinstance(inline, TVShowProviderMetadataInline):
                    inline.can_delete_provider_images = True
        return inlines

    def get_urls(self):
        name = f"catalog_{self.model._meta.model_name}"
        urls = [
            path(
                "provider-card/<int:card_id>/delete-landscape-images/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.delete_provider_images)),
                name=f"{name}_delete_landscape_images",
            ),
        ]
        if self.card_owner in ("movie", "show"):
            urls.append(path(
                "provider-card/<int:card_id>/delete-logos/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.delete_provider_images)),
                {"logos": True},
                name=f"{name}_delete_logos",
            ))
        return urls + super().get_urls()

    def delete_provider_images(self, request, card_id, *, logos=False):
        image_field, exclusion_field = (
            ("logo_images", "excluded_logo_urls") if logos else ("landscape_images", "excluded_landscape_urls")
        )
        card = get_object_or_404(self.provider_card_model, pk=card_id)
        parent = self.get_object(request, str(getattr(card, f"{self.card_owner}_id")))
        if parent is None:
            raise Http404
        if not self.has_change_permission(request, parent):
            raise PermissionDenied

        change_url = reverse(self.route("change"), args=[parent.pk])
        url = request.GET.get("image")
        if url is not None and not any(image["url"] == url for image in getattr(card, image_field)):
            raise Http404
        if request.method == "POST":
            with transaction.atomic():
                card = get_object_or_404(self.provider_card_model.objects.select_for_update(), pk=card_id)
                images = getattr(card, image_field)
                deleted = {image["url"] for image in images if url is None or image["url"] == url}
                if deleted:
                    setattr(card, exclusion_field, sorted(deleted.union(getattr(card, exclusion_field))))
                    setattr(card, image_field, [image for image in images if image["url"] not in deleted])
                    card.save(update_fields=[image_field, exclusion_field])
            message = _("Логотипы удалены.") if logos else _("Горизонтальные изображения удалены.")
            self.message_user(request, message, level=messages.SUCCESS)
            return redirect(change_url)

        if logos:
            title = _("Удалить логотип") if url is not None else _("Удалить все логотипы")
        else:
            title = _("Удалить изображение") if url is not None else _("Удалить все изображения")
        return TemplateResponse(request, "admin/catalog/media/delete_landscape_images.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": title,
            "logos": logos,
            "image_url": url,
            "change_url": change_url,
        })


class ProviderBulkAdminMixin:
    def route(self, suffix):
        return f"admin:catalog_{self.model._meta.model_name}_{suffix}"

    def get_urls(self):
        return [
            path(
                "provider/<str:provider>/full-import/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.full_import_all)),
                name=f"catalog_{self.model._meta.model_name}_full_import_all",
            ),
            path(
                "full-import/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.full_import_all_providers)),
                name=f"catalog_{self.model._meta.model_name}_full_import_all_providers",
            ),
        ] + super().get_urls()

    def can_import_all_providers(self, request):
        return all(self.can_import_all(request, provider) for provider in self.search_providers)

    def changelist_view(self, request, extra_context=None):
        context = dict(extra_context or {})
        if self.can_import_all_providers(request):
            context["full_import_all_providers_action"] = {
                "path": reverse(self.route("full_import_all_providers")),
                "title": _("Обновить всё у всех провайдеров"),
                "icon": "sync",
            }
        return super().changelist_view(request, context)

    def full_import_all_providers(self, request):
        if not self.can_import_all_providers(request):
            raise PermissionDenied
        queryset = self.get_queryset(request)
        list_url = reverse(self.route("changelist"))
        title = _("Обновить всё у всех провайдеров")
        if request.method == "POST":
            media_ids = [str(media.pk) for media in queryset if self.has_change_permission(request, media)]
            if media_ids:
                try:
                    result = queue_all_media_updates.delay(self.card_owner, media_ids, metadata_language(request))
                except (OperationalError, RedisError):
                    self.message_user(
                        request, _("Очередь импорта недоступна. Проверьте подключение к Redis."), messages.ERROR,
                    )
                else:
                    track_import(request, result, _("Все провайдеры"), self.bulk_subject, bulk=True, staged=True)
                    self.message_user(
                        request, _("Импорт поставлен в очередь."), messages.SUCCESS, extra_tags="import-queued",
                    )
            return redirect(list_url)

        return TemplateResponse(request, "admin/catalog/media/full_import_all.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": title,
            "list_url": list_url,
            "count": queryset.count(),
            "empty_message": _("Нет записей для отображения."),
            "bulk_description": _("Обновить все записи этого раздела и автоматически привязать найденные карточки провайдеров."),
        })

    def can_import_all(self, request, provider):
        return self.has_change_permission(request)

    def bulk_cards(self, request, provider):
        return self.provider_card_model.objects.filter(
            provider=provider, **{f"{self.card_owner}_id__in": self.get_queryset(request).values("pk")},
        ).select_related(self.card_owner)

    def full_import_all(self, request, provider):
        if provider not in self.search_providers:
            raise Http404
        if not self.can_import_all(request, provider):
            raise PermissionDenied

        cards = self.bulk_cards(request, provider)
        card_ids = [card.pk for card in cards if self.has_change_permission(request, getattr(card, self.card_owner))]
        list_url = reverse(self.route("changelist"))
        if request.method == "POST":
            if not card_ids:
                self.message_user(request, self.bulk_empty, messages.INFO)
            else:
                try:
                    result = self.enqueue_bulk(provider, card_ids, metadata_language(request))
                except (OperationalError, RedisError):
                    self.message_user(
                        request, _("Очередь импорта недоступна. Проверьте подключение к Redis."), messages.ERROR,
                    )
                else:
                    track_import(request, result, MetadataProvider(provider).label, self.bulk_subject, bulk=True)
                    self.message_user(
                        request, self.bulk_queued, messages.SUCCESS,
                        extra_tags="import-queued",
                    )
            return redirect(list_url)

        return TemplateResponse(request, "admin/catalog/media/full_import_all.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": self.bulk_title,
            "list_url": list_url,
            "provider_label": MetadataProvider(provider).label,
            "count": len(card_ids),
            "empty_message": self.bulk_empty,
            "bulk_description": self.bulk_description(provider),
        })


class HierarchyBulkAdminMixin(ProviderBulkAdminMixin):
    change_list_template = "admin/catalog/media/imdb_search_list.html"
    search_providers = (MetadataProvider.TMDB, MetadataProvider.TVDB)
    bulk_queued = gettext_lazy("Импорт поставлен в очередь.")

    def changelist_view(self, request, extra_context=None):
        groups = [
            {"title": provider.label, "method_name": provider.value, "items": [{
                "title": self.bulk_title, "icon": "sync",
                "path": reverse(self.route("full_import_all"), args=[provider]),
            }]}
            for provider in self.search_providers if self.can_import_all(request, provider)
        ]
        return super().changelist_view(request, {**(extra_context or {}), "hierarchy_bulk_actions": groups})

    def can_import_all(self, request, provider):
        return super().can_import_all(request, provider) and (
            self.card_owner != "season" or request.user.has_perm("catalog.add_episode")
        )

    def bulk_cards(self, request, provider):
        # Для обновления дочерней карточки нужны привязки её родителей у того же провайдера.
        seasons = SeasonProviderMetadata.objects.filter(
            provider=provider,
            season__show_id__in=TVShowProviderMetadata.objects.filter(provider=provider).values("show_id"),
        )
        cards = super().bulk_cards(request, provider)
        if self.card_owner == "season":
            return cards.filter(pk__in=seasons.values("pk"))
        return cards.filter(episode__season_id__in=seasons.values("season_id"))

    def enqueue_bulk(self, provider, card_ids, language):
        return queue_hierarchy_imports.delay(self.card_owner, provider, card_ids, language)


class IMDbRatingChangeList(ChangeList):
    def get_results(self, request):
        super().get_results(request)
        ids_by_item = {}
        for media in self.result_list:
            card = getattr(media.item, "imdb_card", None)
            ids = [card.imdb_id] if card else []
            ids.extend(source.imdb_id for source in media.provider_cards.all() if source.imdb_id)
            ids_by_item[media.pk] = ids

        # Все рейтинги текущей страницы загружаем одним запросом.
        ratings = IMDbRating.objects.in_bulk({imdb_id for ids in ids_by_item.values() for imdb_id in ids})
        for media in self.result_list:
            media.list_imdb_rating = next((
                ratings[imdb_id].average_rating for imdb_id in ids_by_item[media.pk] if imdb_id in ratings
            ), None)


class IMDbRatingAdminMixin:
    def can_link_by_imdb(self, request, object_id, provider):
        media = self.get_object(request, object_id) if object_id else None
        if media is None or not self.has_change_permission(request, media) or not linked_imdb_id(media):
            return False
        if isinstance(media, Episode) and not (
            media.season.provider_cards.filter(provider=provider).exists()
            and media.season.show.provider_cards.filter(provider=provider).exists()
        ):
            return False
        return not media.provider_cards.filter(provider=provider).exists()

    def link_by_imdb(self, request, object_id, provider):
        if not self.can_link_by_imdb(request, object_id, provider):
            raise PermissionDenied
        media = self.get_object(request, object_id)
        try:
            link_provider_by_imdb(media, provider, language=metadata_language(request))
        except (RelinkError, TMDBSearchError, TVDBError) as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            self.message_user(request, _("Карточка провайдера привязана по IMDb ID."), messages.SUCCESS)
        url = reverse(f"admin:catalog_{self.model._meta.model_name}_change", args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    def has_tmdb_link_by_imdb_permission(self, request, object_id=None):
        return self.can_link_by_imdb(request, object_id, MetadataProvider.TMDB)

    @action(
        description=gettext_lazy("Привязать по IMDb ID"),
        permissions=["tmdb_link_by_imdb"], url_path="tmdb-link-by-imdb", icon="link",
        dialog={"title": gettext_lazy("Привязать по IMDb ID"), "form_submit_text": gettext_lazy("Привязать")},
    )
    def tmdb_link_by_imdb(self, request, form, object_id):
        return self.link_by_imdb(request, object_id, MetadataProvider.TMDB)

    def has_tvdb_link_by_imdb_permission(self, request, object_id=None):
        return self.can_link_by_imdb(request, object_id, MetadataProvider.TVDB)

    @action(
        description=gettext_lazy("Привязать по IMDb ID"),
        permissions=["tvdb_link_by_imdb"], url_path="tvdb-link-by-imdb", icon="link",
        dialog={"title": gettext_lazy("Привязать по IMDb ID"), "form_submit_text": gettext_lazy("Привязать")},
    )
    def tvdb_link_by_imdb(self, request, form, object_id):
        return self.link_by_imdb(request, object_id, MetadataProvider.TVDB)

    @admin.display(description=gettext_lazy("Рейтинг IMDb из 10"))
    def imdb_rating(self, media):
        return media.list_imdb_rating

    def has_refresh_metacritic_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return media is not None and self.has_change_permission(request, media) and bool(linked_imdb_id(media))

    @action(
        description="OMDb",
        permissions=["refresh_metacritic"], url_path="refresh-metacritic", icon="sync",
        dialog={"title": gettext_lazy("Обновить оценки через OMDb"), "form_submit_text": gettext_lazy("Обновить")},
    )
    def refresh_metacritic(self, request, form, object_id):
        if request.method != "POST" or not self.has_refresh_metacritic_permission(request, object_id):
            raise PermissionDenied
        media = self.get_object(request, object_id)
        try:
            scores = refresh_omdb_ratings(linked_imdb_id(media))
        except (OMDbError, ProviderCredentialsError) as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            if all(score is None for score in scores):
                self.message_user(request, _("OMDb не вернул оценки Metacritic и Rotten Tomatoes."), messages.INFO)
            else:
                self.message_user(request, _("Оценки OMDb обновлены."), messages.SUCCESS)
        url = reverse(f"admin:catalog_{self.model._meta.model_name}_change", args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "imdb_ratings") if obj is not None else fields

    @admin.display(description="IMDb")
    def imdb_ratings(self, media):
        cards = {}
        for card in media.provider_cards.all():
            imdb_id = normalize_imdb_id(card.imdb_id)
            if imdb_id:
                cards.setdefault(imdb_id, card)
        if imdb_card := getattr(media.item, "imdb_card", None):
            cards[imdb_card.imdb_id] = imdb_card
        ratings = IMDbRating.objects.in_bulk(cards)
        metacritic = MetacriticRating.objects.in_bulk(cards)
        return render_to_string("admin/catalog/media/imdb_ratings.html", {
            "entries": [
                {
                    "link": imdb_link(card), "title": card.localized_title(get_language()) if card is imdb_card else "",
                    "year": getattr(card, "year", None), "rating": ratings.get(imdb_id),
                    "metacritic": metacritic.get(imdb_id),
                    "localized_titles": [
                        (code, label, card.title_for_language(code)) for code, label in LANGUAGES
                    ] if card is imdb_card else (),
                }
                for imdb_id, card in cards.items()
            ],
        })


@admin.register(Episode)
class EpisodeAdmin(MediaClientLinkAdminMixin, HierarchyBulkAdminMixin, IMDbSearchAdminMixin, IMDbRatingAdminMixin, ProviderTitlesMixin, ViewingAdminMixin, CreditsAdminMixin, ModelAdmin):
    client_kind = MediaKind.EPISODE
    list_filter = MEDIA_LIST_FILTERS
    provider_card_model = EpisodeProviderMetadata
    card_owner = "episode"
    bulk_title = bulk_subject = gettext_lazy("Полное обновление всех эпизодов")
    bulk_empty = gettext_lazy("Нет эпизодов с привязками к этому провайдеру.")

    @staticmethod
    def bulk_description(provider):
        return _("В фоне обновить карточки и титры этих эпизодов.")

    actions_detail = (
        "show_credits", "viewing",
        {"title": "TMDB", "items": ["tmdb_link_by_imdb", "tmdb_auto_link_episode", "tmdb_update_episode", "tmdb_full_episode", "tmdb_refresh_credits"]},
        {"title": "TheTVDB", "items": ["tvdb_link_by_imdb", "tvdb_auto_link_episode", "tvdb_link_episode", "tvdb_update_episode", "tvdb_full_episode"]},
    )
    change_list_template = "admin/catalog/media/imdb_search_list.html"
    list_display = ("number", "tmdb_title", "tvdb_title", "imdb_title", "imdb_rating", "season", "show_title", "item_id")

    def get_changelist(self, request, **kwargs):
        return IMDbRatingChangeList

    @admin.display(description=gettext_lazy("Название IMDb"))
    def imdb_title(self, episode):
        return getattr(getattr(episode.item, "imdb_card", None), "title", None)
    list_select_related = ("season__show",)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and any(request.user.has_perm(perm) for perm in (
            "catalog.view_episodeprovidermetadata", "catalog.change_episodeprovidermetadata",
        )):
            return (*fields, "provider_details")
        return fields

    @admin.display(description=gettext_lazy("Карточки провайдеров"))
    def provider_details(self, episode):
        cards = {card.provider: card for card in episode.provider_cards.all()}
        language = get_language()
        sources = []
        for provider in MetadataProvider:
            source = {"provider": provider.label, "card": cards.get(provider)}
            if card := source["card"]:
                source["imdb"] = imdb_link(card)
                source["translations"] = sorted(
                    card.translations.all(), key=lambda entry: (entry.language != language, entry.language),
                )
                if provider == MetadataProvider.TVDB:
                    source["thumbnail_url"] = source["large_url"] = artwork_url(card.still_path)
                elif card.still_path.startswith("/"):
                    path = quote(card.still_path)
                    source["thumbnail_url"] = f"https://image.tmdb.org/t/p/w300{path}"
                    source["large_url"] = f"https://image.tmdb.org/t/p/original{path}"
            sources.append(source)
        return render_to_string("admin/catalog/episode/provider_details.html", {"sources": sources})

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("item__imdb_card").prefetch_related(
            "provider_cards__translations",
            tv_cards_by_priority("season__show__provider_cards"),
        )

    def can_update_episode(self, request, object_id, provider, *, linked=None):
        episode = self.get_object(request, object_id) if object_id else None
        if not episode or not self.has_change_permission(request, episode):
            return False
        if not (
            episode.season.provider_cards.filter(provider=provider).exists()
            and any(card.provider == provider for card in episode.season.show.provider_cards.all())
        ):
            return False
        return linked is None or episode.provider_cards.filter(provider=provider).exists() == linked

    def has_tmdb_update_episode_permission(self, request, object_id=None):
        return self.can_update_episode(request, object_id, MetadataProvider.TMDB, linked=True)

    def has_tmdb_auto_link_episode_permission(self, request, object_id=None):
        return self.can_update_episode(request, object_id, MetadataProvider.TMDB, linked=False)

    def has_tvdb_auto_link_episode_permission(self, request, object_id=None):
        return self.can_update_episode(request, object_id, MetadataProvider.TVDB, linked=False)

    def has_tvdb_link_episode_permission(self, request, object_id=None):
        return self.can_update_episode(request, object_id, MetadataProvider.TVDB, linked=False)

    def has_tvdb_update_episode_permission(self, request, object_id=None):
        return self.can_update_episode(request, object_id, MetadataProvider.TVDB, linked=True)

    @action(
        description=gettext_lazy("Попробовать привязать автоматически"),
        permissions=["tmdb_auto_link_episode"], url_path="tmdb-auto-link", icon="link",
        dialog={
            "title": gettext_lazy("Попробовать привязать автоматически"),
            "description": gettext_lazy("Найти эпизод с таким же номером в привязанном сезоне провайдера."),
            "form_submit_text": gettext_lazy("Привязать"),
        },
    )
    def tmdb_auto_link_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TMDB, auto_link=True)

    @action(
        description=gettext_lazy("Попробовать привязать автоматически"),
        permissions=["tvdb_auto_link_episode"], url_path="tvdb-auto-link", icon="link",
        dialog={
            "title": gettext_lazy("Попробовать привязать автоматически"),
            "description": gettext_lazy("Найти эпизод с таким же номером в привязанном сезоне провайдера."),
            "form_submit_text": gettext_lazy("Привязать"),
        },
    )
    def tvdb_auto_link_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TVDB, auto_link=True)

    @action(
        description=gettext_lazy("Обновить карточку эпизода TMDB"),
        permissions=["tmdb_update_episode"], url_path="tmdb-update", icon="refresh",
        dialog={"title": gettext_lazy("Обновить карточку эпизода TMDB"),
                "form_submit_text": gettext_lazy("Загрузить")},
    )
    def tmdb_update_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TMDB)

    @action(
        description=gettext_lazy("Привязать TheTVDB"),
        permissions=["tvdb_link_episode"], url_path="tvdb-link", icon="link",
        dialog={"title": gettext_lazy("Привязать TheTVDB"), "form_class": TVDBEpisodeForm,
                "form_submit_text": gettext_lazy("Загрузить")},
    )
    def tvdb_link_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TVDB, form.cleaned_data["external_id"])

    @action(
        description=gettext_lazy("Обновить карточку TheTVDB"),
        permissions=["tvdb_update_episode"], url_path="tvdb-update", icon="refresh",
        dialog={"title": gettext_lazy("Обновить карточку TheTVDB"),
                "form_submit_text": gettext_lazy("Обновить")},
    )
    def tvdb_update_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TVDB)

    @action(
        description=gettext_lazy("Обновить всё из TheTVDB"),
        permissions=["tvdb_update_episode"], url_path="tvdb-full-episode", icon="sync",
        dialog={"title": gettext_lazy("Обновить всё из TheTVDB"),
                "description": gettext_lazy("Обновить карточку и титры эпизода."),
                "form_submit_text": gettext_lazy("Обновить")},
    )
    def tvdb_full_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TVDB, include_credits=True)

    @action(
        description=gettext_lazy("Обновить всё из TMDB"),
        permissions=["tmdb_update_episode"], url_path="tmdb-full-episode", icon="sync",
        dialog={"title": gettext_lazy("Обновить всё из TMDB"),
                "description": gettext_lazy("Обновить карточку и титры эпизода."),
                "form_submit_text": gettext_lazy("Обновить")},
    )
    def tmdb_full_episode(self, request, form, object_id):
        return self.run_episode_update(request, object_id, MetadataProvider.TMDB, include_credits=True)

    def run_episode_update(self, request, object_id, provider, external_id=None, *, auto_link=False, include_credits=False):
        episode = get_object_or_404(Episode.objects.select_related("season__show"), pk=object_id)
        try:
            refresh_episode(episode, provider, external_id, auto_link=auto_link, include_credits=include_credits)
        except (TMDBSearchError, TVDBError) as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            message = _("Эпизод привязан.") if auto_link else _("Карточка эпизода обновлена.")
            if include_credits:
                message = _("Карточка и титры эпизода обновлены.")
            self.message_user(request, message, messages.SUCCESS)
        url = reverse("admin:catalog_episode_change", args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    def has_tmdb_refresh_credits_permission(self, request, object_id=None):
        episode = self.get_object(request, object_id) if object_id else None
        return (
            episode is not None
            and self.has_change_permission(request, episode)
            and episode.provider_cards.filter(provider=MetadataProvider.TMDB).exists()
        )

    @action(
        description=gettext_lazy("Загрузить титры TMDB"),
        permissions=["tmdb_refresh_credits"],
        url_path="tmdb-credits",
        icon="groups",
        dialog={
            "title": gettext_lazy("Загрузить титры TMDB"),
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tmdb_refresh_credits(self, request, form, object_id):
        card = get_object_or_404(
            EpisodeProviderMetadata.objects.select_related("episode__season__show"),
            episode_id=object_id, provider=MetadataProvider.TMDB,
        )
        try:
            import_tmdb_credits(card.episode, card)
        except TMDBSearchError as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            self.message_user(request, _("Титры TMDB обновлены."), messages.SUCCESS)
        url = reverse("admin:catalog_episode_change", args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    @admin.display(description=gettext_lazy("Сериал"))
    def show_title(self, episode):
        return str(episode.season.show)


def can_view_episodes(request):
    return any(
        request.user.has_perm(permission)
        for permission in ("catalog.view_episode", "catalog.change_episode")
    )


class SeasonEpisodesSection(TemplateSection):
    template_name = "admin/catalog/season/episodes_section.html"

    def get_context_data(self, request, instance):
        if not can_view_episodes(request):
            return {"can_view_episodes": False}

        rows = []
        for episode in instance.episodes.all():
            sources = [
                {"card": card, "title": translated_card_title((card,))}
                for card in episode.provider_cards.all()
            ]
            rows.append({"episode": episode, "sources": sources or [{}]})
        return {"can_view_episodes": True, "rows": rows}


class SeasonChangeList(ChangeList):
    def get_results(self, request):
        super().get_results(request)
        season_ids = [season.pk for season in self.result_list]
        averages = season_imdb_averages(season_ids, SiteSettings.get_solo().tv_provider_priority)
        tmdb_ratings = season_tmdb_ratings(season_ids)
        for season in self.result_list:
            season.list_tmdb_rating = tmdb_ratings.get(season.pk)
            season.list_imdb_average = averages.get(season.pk)

    def get_queryset(self, request, exclude_parameters=None):
        queryset = super().get_queryset(request, exclude_parameters)
        if not can_view_episodes(request):
            return queryset

        return queryset.prefetch_related(
            Prefetch(
                "episodes",
                queryset=Episode.objects.order_by("number").prefetch_related(
                    Prefetch(
                        "provider_cards",
                        queryset=EpisodeProviderMetadata.objects.order_by("provider").prefetch_related("translations"),
                    )
                ),
            )
        )


@admin.register(Season)
class SeasonAdmin(MediaClientLinkAdminMixin, MediaCompaniesAdminMixin, LandscapeImagesAdminMixin, HierarchyBulkAdminMixin, ViewingAdminMixin, CreditsAdminMixin, ModelAdmin):
    client_kind = MediaKind.SEASON
    list_filter = MEDIA_LIST_FILTERS
    list_display = ("title", "number", "show", "tmdb_rating", "imdb_average", "item_id")
    list_select_related = ("show",)
    inlines = [SeasonProviderMetadataInline, EpisodeInline]
    provider_card_model = SeasonProviderMetadata
    card_owner = "season"
    bulk_title = bulk_subject = gettext_lazy("Полное обновление всех сезонов")
    bulk_empty = gettext_lazy("Нет сезонов с привязками к этому провайдеру.")

    @staticmethod
    def bulk_description(provider):
        return _("В фоне обновить карточки сезонов, их эпизоды и титры эпизодов.")

    actions_detail = (
        "show_credits", "viewing",
        {"title": "TMDB", "items": ["tmdb_refresh_season", "tmdb_load_episodes", "tmdb_import_full"]},
        {"title": "TheTVDB", "items": ["tvdb_refresh_season", "tvdb_load_episodes", "tvdb_import_full"]},
    )
    list_sections = [SeasonEpisodesSection]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "tmdb_rating", "imdb_average") if obj is not None else fields

    @admin.display(description=gettext_lazy("Рейтинг TMDB из 10"))
    def tmdb_rating(self, season):
        if hasattr(season, "list_tmdb_rating"):
            return season.list_tmdb_rating
        return season_tmdb_ratings([season.pk]).get(season.pk)

    @admin.display(description=gettext_lazy("Средний рейтинг эпизодов по IMDb"))
    def imdb_average(self, season):
        if hasattr(season, "list_imdb_average"):
            return season.list_imdb_average
        return season_imdb_averages([season.pk], SiteSettings.get_solo().tv_provider_priority).get(season.pk)

    def get_changelist(self, request, **kwargs):
        return SeasonChangeList

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            cards_by_priority(
                "provider_cards", SeasonProviderMetadata, SiteSettings.get_solo().tv_provider_priority
            ),
            tv_cards_by_priority("show__provider_cards"),
        )

    @admin.display(description=gettext_lazy("Название"))
    def title(self, season):
        return translated_card_title(season.provider_cards.all()) or str(season)

    def has_tmdb_load_episodes_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_episode")
            and self.has_season_provider_permission(request, object_id, MetadataProvider.TMDB)
        )

    def has_tvdb_load_episodes_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_episode")
            and self.has_season_provider_permission(request, object_id, MetadataProvider.TVDB)
        )

    def has_tmdb_refresh_season_permission(self, request, object_id=None):
        return self.has_season_provider_permission(request, object_id, MetadataProvider.TMDB)

    def has_tvdb_refresh_season_permission(self, request, object_id=None):
        return self.has_season_provider_permission(request, object_id, MetadataProvider.TVDB)

    def has_season_provider_permission(self, request, object_id, provider):
        season = self.get_object(request, object_id) if object_id else None
        return (
            season is not None
            and self.has_change_permission(request, season)
            and any(card.provider == provider for card in season.provider_cards.all())
            and any(card.provider == provider for card in season.show.provider_cards.all())
        )

    @action(
        description=gettext_lazy("Загрузить эпизоды TMDB"),
        permissions=["tmdb_load_episodes"],
        url_path="tmdb-episodes",
        icon="live_tv",
        dialog={
            "title": gettext_lazy("Загрузить эпизоды TMDB"),
            "description": gettext_lazy("Загрузить эпизоды сезона и их переводы из TMDB."),
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tmdb_load_episodes(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TMDB,
            lambda card, show_card: import_tmdb_episodes(card, show_card, language=metadata_language(request)),
            _("Эпизоды TMDB загружены."),
        )

    @action(
        description=gettext_lazy("Обновить карточку сезона TMDB"),
        permissions=["tmdb_refresh_season"],
        url_path="tmdb-refresh-season",
        icon="refresh",
        dialog={
            "title": gettext_lazy("Обновить карточку сезона TMDB"),
            "form_submit_text": gettext_lazy("Обновить"),
        },
    )
    def tmdb_refresh_season(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TMDB,
            lambda card, show_card: refresh_tmdb_season(card, show_card, language=metadata_language(request)),
            _("Карточка сезона TMDB обновлена."),
        )

    @action(
        description=gettext_lazy("Обновить всё из TMDB"),
        permissions=["tmdb_load_episodes"],
        url_path="tmdb-full-import",
        icon="sync",
        dialog={
            "title": gettext_lazy("Обновить всё из TMDB"),
            "description": gettext_lazy("В фоне обновить карточку этого сезона и загрузить его эпизоды."),
            "form_submit_text": gettext_lazy("Запустить импорт"),
        },
    )
    def tmdb_import_full(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TMDB,
            lambda card, show_card: self.queue_season_import(request, card, show_card),
            _("Импорт поставлен в очередь."), extra_tags="import-queued",
        )

    @action(
        description=gettext_lazy("Загрузить эпизоды TheTVDB"),
        permissions=["tvdb_load_episodes"],
        url_path="tvdb-episodes",
        icon="live_tv",
        dialog={
            "title": gettext_lazy("Загрузить эпизоды TheTVDB"),
            "description": gettext_lazy("Загрузить эпизоды сезона и их переводы из TheTVDB."),
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tvdb_load_episodes(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TVDB,
            import_tvdb_episodes,
            _("Эпизоды TheTVDB загружены."),
        )

    @action(
        description=gettext_lazy("Обновить всё из TheTVDB"),
        permissions=["tvdb_load_episodes"],
        url_path="tvdb-full-import",
        icon="sync",
        dialog={
            "title": gettext_lazy("Обновить всё из TheTVDB"),
            "description": gettext_lazy("В фоне обновить карточку этого сезона и загрузить его эпизоды."),
            "form_submit_text": gettext_lazy("Запустить импорт"),
        },
    )
    def tvdb_import_full(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TVDB,
            lambda card, show_card: self.queue_season_import(request, card, show_card),
            _("Импорт поставлен в очередь."), extra_tags="import-queued",
        )

    def queue_season_import(self, request, card, show_card):
        result = enqueue_season_import(card, show_card, language=metadata_language(request))
        track_import(request, result, card.get_provider_display(), f"{show_card.show} · {card.season}")

    @action(
        description=gettext_lazy("Обновить карточку сезона TheTVDB"),
        permissions=["tvdb_refresh_season"],
        url_path="tvdb-refresh-season",
        icon="refresh",
        dialog={
            "title": gettext_lazy("Обновить карточку сезона TheTVDB"),
            "form_submit_text": gettext_lazy("Обновить"),
        },
    )
    def tvdb_refresh_season(self, request, form, object_id):
        return self.run_season_action(
            request, object_id, MetadataProvider.TVDB, refresh_tvdb_season,
            _("Карточка сезона TheTVDB обновлена."),
        )

    def run_season_action(self, request, object_id, provider, operation, success_message, *, extra_tags=""):
        card = get_object_or_404(
            SeasonProviderMetadata.objects.select_related("season"),
            season_id=object_id, provider=provider,
        )
        show_card = get_object_or_404(
            TVShowProviderMetadata, show_id=card.season.show_id, provider=provider
        )
        try:
            operation(card, show_card)
        except (TMDBSearchError, TVDBError) as error:
            self.message_user(request, str(error), level=messages.ERROR)
        except (OperationalError, RedisError):
            self.message_user(
                request, _("Очередь импорта недоступна. Проверьте подключение к Redis."),
                level=messages.ERROR,
            )
        else:
            self.message_user(request, success_message, level=messages.SUCCESS, extra_tags=extra_tags)
        change_url = reverse("admin:catalog_season_change", args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": change_url})
        return redirect(change_url)

def can_view_seasons(request):
    return any(
        request.user.has_perm(permission)
        for permission in ("catalog.view_season", "catalog.change_season")
    )


class TVShowSeasonsSection(TemplateSection):
    template_name = "admin/catalog/tvshow/seasons_section.html"

    def get_context_data(self, request, instance):
        if not can_view_seasons(request):
            return {"can_view_seasons": False}

        rows = []
        for season in instance.seasons.all():
            cards = season.provider_cards.all()
            rows.append({
                "season": season,
                "title": translated_card_title(cards),
                "air_date": next((card.air_date for card in cards if card.air_date is not None), None),
                "episode_count": next(
                    (card.episode_count for card in cards if card.episode_count is not None), None
                ),
            })
        return {"can_view_seasons": True, "rows": rows}


class MediaTitleChangeList(ChangeList):
    def _get_default_ordering(self):
        # Псевдоним sort_title доступен в списке после подготовки запроса в админке.
        # The sort_title alias is available in the changelist after the admin prepares the query.
        return ("sort_title",)


class TVShowChangeList(MediaTitleChangeList):
    def get_queryset(self, request, exclude_parameters=None):
        queryset = super().get_queryset(request, exclude_parameters)
        if can_view_seasons(request):
            # Сезоны раскрываются в уже отрисованной таблице, поэтому загружаем их сразу для всей страницы.
            # Seasons expand in the rendered table, so fetch them for the whole page up front.
            queryset = queryset.prefetch_related(
                Prefetch(
                    "seasons",
                    queryset=Season.objects.order_by("number").prefetch_related(
                        cards_by_priority(
                            "provider_cards",
                            SeasonProviderMetadata,
                            SiteSettings.get_solo().tv_provider_priority,
                        )
                    ),
                )
            )
        return queryset


class TMDBMediaAdmin(MediaClientLinkAdminMixin, LandscapeImagesAdminMixin, ProviderBulkAdminMixin, IMDbSearchAdminMixin, ViewingAdminMixin, CreditsAdminMixin, ModelAdmin):
    list_filter = MEDIA_LIST_FILTERS
    change_list_template = "admin/catalog/media/change_list.html"
    change_form_before_template = "admin/catalog/media/user_rating.html"

    def get_changelist(self, request, **kwargs):
        return MediaTitleChangeList

    def get_queryset(self, request):
        settings = SiteSettings.get_solo()
        priority = getattr(settings, self.priority_setting)
        queryset = super().get_queryset(request).select_related("item__imdb_card").prefetch_related(
            cards_by_priority("provider_cards", self.provider_card_model, priority)
        )
        changelist_url_name = f"catalog_{self.model._meta.model_name}_changelist"
        if getattr(request.resolver_match, "url_name", None) != changelist_url_name:
            return queryset

        # Выбираем по одному значению на медиаобъект до сортировки и разбиения на страницы.
        # Pick one value per media item before sorting and pagination.
        cards = ordered_provider_cards(self.provider_card_model, priority).filter(
            **{f"{self.card_owner}_id": OuterRef("pk")}
        )
        tmdb = cards.filter(provider=MetadataProvider.TMDB)
        translations = cards.filter(translations__title__gt="")
        localized_translations = cards.filter(translations__title__gt="", translations__language=get_language())
        original_title = Subquery(cards.exclude(original_title="").values("original_title")[:1])
        imdb_ratings = IMDbRating.objects.order_by()
        linked_imdb_rating = imdb_ratings.filter(imdb_id=OuterRef("item__imdb_card__imdb_id"))
        provider_imdb_rating = cards.annotate(
            rating=Subquery(imdb_ratings.filter(imdb_id=OuterRef("imdb_id")).values("average_rating")[:1]),
        ).filter(rating__isnull=False)
        jellyfin_title = JellyfinCard.objects.filter(item_id=OuterRef("pk")).values("title")[:1]
        user_rating = UserRating.objects.filter(user=request.user, item_id=OuterRef("pk"))

        return queryset.alias(
            sort_title=Lower(Coalesce(
                Subquery(localized_translations.values("translations__title")[:1]),
                original_title,
                Subquery(translations.values("translations__title")[:1]),
                "item__imdb_card__title",
                Subquery(jellyfin_title),
                output_field=TextField(),
            )),
            sort_original_title=Lower(original_title),
            sort_tmdb_rating=Subquery(tmdb.values("vote_average")[:1]),
            **self.provider_sort_fields(cards, tmdb),
        ).annotate(
            list_imdb_rating=Coalesce(
                Subquery(linked_imdb_rating.values("average_rating")[:1]),
                Subquery(provider_imdb_rating.values("rating")[:1]),
            ),
            list_user_rating=Subquery(user_rating.values("value")[:1]),
            list_rating_scale=Value(settings.rating_scale),
        )

    @staticmethod
    def tmdb_card(media):
        return next(
            (
                card for card in media.provider_cards.all()
                if card.provider == TVShowProviderMetadata.Provider.TMDB
            ),
            None,
        )

    @admin.display(description=gettext_lazy("Оригинальное название"), ordering="sort_original_title")
    def original_title(self, media):
        return next((card.original_title for card in media.provider_cards.all() if card.original_title), None)

    @admin.display(description=gettext_lazy("Рейтинг TMDB из 10"), ordering="sort_tmdb_rating")
    def tmdb_rating(self, media):
        return getattr(self.tmdb_card(media), "vote_average", None)

    @admin.display(description=gettext_lazy("Рейтинг IMDb из 10"), ordering="list_imdb_rating")
    def media_imdb_rating(self, media):
        return media.list_imdb_rating

    @admin.display(description=gettext_lazy("Моя оценка"), ordering="list_user_rating")
    def my_rating(self, media):
        scale = media.list_rating_scale
        value = display_rating(media.list_user_rating, scale)
        if value is None:
            return None
        return _("%(value)s из %(maximum)s") % {
            "value": localize(value),
            "maximum": rating_limits(scale)[0],
        }

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None:
            scale = SiteSettings.get_solo().rating_scale
            value = UserRating.objects.filter(user=request.user, item_id=obj.pk).values_list(
                "value", flat=True
            ).first()
            context["user_rating"] = display_rating(value, scale)
            context["rating_maximum"] = rating_limits(scale)[0]
        return super().render_change_form(request, context, add, change, form_url, obj)

    def has_set_user_rating_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return media is not None and self.has_view_or_change_permission(request, media)

    def changelist_view(self, request, extra_context=None):
        groups = []
        for provider in self.search_providers:
            search = reverse(self.route(f"{provider}_search"))
            items = [
                {"title": _("Поиск по названию и году"), "path": f"{search}?mode=title", "icon": "search"},
                {"title": _("Поиск по ID"), "path": f"{search}?mode=id", "icon": "tag"},
            ]
            if self.can_import_all(request, provider):
                items.append({
                    "title": self.bulk_title,
                    "path": reverse(self.route("full_import_all"), args=[provider]),
                    "icon": "sync",
                })
            groups.append({"title": provider.label, "method_name": provider.value, "items": items})
        return super().changelist_view(request, {**(extra_context or {}), "provider_actions": groups})

    def can_import_all(self, request, provider):
        return self.has_change_permission(request)

    def get_urls(self):
        tvdb_urls = [
            path("tvdb-search/", self.admin_site.admin_view(self.tvdb_search), name=f"catalog_{self.model._meta.model_name}_tvdb_search"),
            path(
                "tvdb-search/<int:external_id>/create/",
                self.admin_site.admin_view(require_POST(self.tvdb_create)),
                name=f"catalog_{self.model._meta.model_name}_tvdb_create",
            ),
        ] if MetadataProvider.TVDB in self.search_providers else []
        return [
            path(
                "<uuid:object_id>/provider/<str:provider>/replace/<int:external_id>/",
                self.admin_site.admin_view(self.relink_confirm),
                name=f"catalog_{self.model._meta.model_name}_relink_confirm",
            ),
            path(
                "<uuid:object_id>/provider/<str:provider>/restore/<int:archive_id>/",
                self.admin_site.admin_view(self.relink_confirm),
                name=f"catalog_{self.model._meta.model_name}_relink_restore",
            ),
            path(
                "tmdb-search/",
                self.admin_site.admin_view(self.tmdb_search),
                name=f"catalog_{self.model._meta.model_name}_tmdb_search",
            ),
            path(
                "tmdb-search/<int:external_id>/create/",
                self.admin_site.admin_view(require_POST(self.tmdb_create)),
                name=f"catalog_{self.model._meta.model_name}_tmdb_create",
            ),
        ] + tvdb_urls + super().get_urls()

    def tvdb_search(self, request):
        return self.provider_search(request, MetadataProvider.TVDB)

    def tvdb_create(self, request, external_id):
        if not (self.has_add_permission(request) and self.has_view_permission(request)):
            raise PermissionDenied
        if not 1 <= external_id <= 2147483647:
            raise Http404
        return self.create_from_provider(request, lambda: self.import_from_tvdb(external_id), "tvdb")

    def relink_media(self, request, object_id, provider):
        if provider not in self.search_providers:
            raise Http404
        media = get_object_or_404(self.get_queryset(request), pk=object_id)
        if not self.has_change_permission(request, media):
            raise PermissionDenied
        current = get_object_or_404(media.provider_cards, provider=provider)
        return media, current

    def has_tvdb_relink_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return (
            media is not None and self.has_change_permission(request, media)
            and any(card.provider == MetadataProvider.TVDB for card in media.provider_cards.all())
        )

    @action(
        description=gettext_lazy("Найти другую карточку"), permissions=["tmdb_refresh"],
        url_path="tmdb-relink", icon="search",
    )
    def tmdb_relink(self, request, object_id):
        return self.relink_search(request, object_id, MetadataProvider.TMDB)

    @action(
        description=gettext_lazy("Найти другую карточку"), permissions=["tvdb_relink"],
        url_path="tvdb-relink", icon="search",
    )
    def tvdb_relink(self, request, object_id):
        return self.relink_search(request, object_id, MetadataProvider.TVDB)

    def relink_search(self, request, object_id, provider):
        media, current = self.relink_media(request, object_id, provider)
        response = self.provider_search(request, provider, relink_media=media)
        history = ProviderCardHistory.objects.filter(item_id=media.pk, provider=provider)
        response.context_data["provider_history"] = history.order_by("-archived_at", "-pk")
        return response

    def relink_confirm(self, request, object_id, provider, external_id=None, archive_id=None):
        provider = MetadataProvider(provider) if provider in self.search_providers else provider
        media, current = self.relink_media(request, object_id, provider)
        archive = None
        if archive_id is not None:
            archive = get_object_or_404(ProviderCardHistory, pk=archive_id, item_id=media.pk, provider=provider)
            external_id = archive.external_id
        elif not 1 <= external_id <= 2147483647:
            raise Http404
        external_id = str(external_id)
        search_url = reverse(self.route(f"{provider}_relink"), args=[media.pk])
        error = None
        existing_url = ""
        candidate = self.mark_existing_results(request, provider, [{"id": external_id}])[0]
        if candidate["exists"]:
            existing_url = candidate["existing_url"]
            error = _("Выбранный ID уже привязан.")
        else:
            try:
                if request.method == "POST":
                    if request.POST.get("current_card") != str(current.pk):
                        raise RelinkError(_("Привязка изменилась. Откройте поиск снова."))
                    fetched = None if archive else fetch_card(media, provider, int(external_id), metadata_language(request))
                    replace_card(media, provider, current.pk, external_id, fetched=fetched, archive_id=archive_id)
                    self.message_user(request, _("Привязка провайдера обновлена."), messages.SUCCESS)
                    return self.redirect_to_media(request, media.pk)
                if archive:
                    candidate["name"] = archive.snapshot["fields"]["original_title"]
                else:
                    candidate = self.result_by_id(provider, int(external_id), metadata_language(request))
            except (RelinkError, TMDBSearchError, TVDBError) as exc:
                error = str(exc)
        return TemplateResponse(request, "admin/catalog/media/relink_confirm.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Подтвердить замену карточки провайдера"),
            "current": current,
            "candidate": candidate,
            "search_url": search_url,
            "existing_url": existing_url,
            "error": error,
        })

    def has_tmdb_refresh_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return (
            media is not None
            and self.has_change_permission(request, media)
            and any(
                card.provider == TVShowProviderMetadata.Provider.TMDB
                for card in media.provider_cards.all()
            )
        )

    @action(
        description=gettext_lazy("Обновить карточку TMDB"),
        permissions=["tmdb_refresh"],
        url_path="tmdb-refresh",
        icon="refresh",
        dialog={
            "title": gettext_lazy("Обновить карточку TMDB"),
            "description": gettext_lazy("Загрузить метаданные на русском, украинском и английском."),
            "form_submit_text": gettext_lazy("Обновить"),
        },
    )
    def tmdb_refresh(self, request, form, object_id):
        return self.run_tmdb_action(
            request, object_id, self.refresh_from_tmdb, _("Карточка TMDB обновлена.")
        )

    def run_tmdb_action(self, request, object_id, operation, success_message):
        card = get_object_or_404(
            self.provider_card_model,
            **{self.card_owner + "_id": object_id},
            provider=TVShowProviderMetadata.Provider.TMDB,
        )
        try:
            operation(card, language=metadata_language(request))
        except TMDBSearchError as error:
            self.message_user(request, str(error), level=messages.ERROR)
        else:
            self.message_user(request, success_message, level=messages.SUCCESS)
        return self.redirect_to_media(request, object_id)

    def redirect_to_media(self, request, object_id):
        change_url = reverse(self.route("change"), args=[object_id])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": change_url})
        return redirect(change_url)

    def tmdb_create(self, request, external_id):
        if not (self.has_add_permission(request) and self.has_view_permission(request)):
            raise PermissionDenied
        language = request.POST.get("language")
        if not 1 <= external_id <= 2147483647 or language not in TMDB_LANGUAGES:
            raise Http404

        return self.create_from_provider(request, lambda: self.import_from_tmdb(external_id, language=language), "tmdb")

    def create_from_provider(self, request, operation, provider):
        try:
            media, created = operation()
        except (TMDBSearchError, TVDBError) as error:
            self.message_user(request, str(error), level=messages.ERROR)
            search_params = {"q": 200, "page": 3, "year": 4, "external_id": 10, "mode": 5}
            params = urlencode({
                key: request.POST[key][:limit] for key, limit in search_params.items()
                if request.POST.get(key)
            })
            search_url = reverse(self.route(f"{provider}_search"))
            return redirect(f"{search_url}?{params}")

        self.message_user(
            request,
            self.created_message if created else self.existing_message,
            level=messages.SUCCESS if created else messages.INFO,
        )
        return redirect(self.route("change"), media.pk)

    def tmdb_search(self, request):
        return self.provider_search(request, MetadataProvider.TMDB)

    def provider_search(self, request, provider, *, link_movie=None, relink_media=None):
        if link_movie is None and relink_media is None and not self.has_view_permission(request):
            raise PermissionDenied

        is_tmdb = provider == MetadataProvider.TMDB
        query = request.GET.get("q", "").strip()[:200]
        page = request.GET.get("page", "1")
        mode = request.GET.get("mode")
        show_title_search = mode != "id"
        show_id_search = mode != "title"
        if not show_title_search:
            query = ""
        external_id = request.GET.get("external_id", "").strip() if show_id_search else ""
        year = request.GET.get("year", "").strip() if show_title_search else ""
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": self.search_title if is_tmdb else self.tvdb_search_title,
            "search_label": _("Поиск в TMDB") if is_tmdb else _("Поиск в TheTVDB"),
            "provider_label": provider.label,
            "is_tmdb": is_tmdb,
            "query_label": self.query_label,
            "empty_results": self.empty_results,
            "list_url": reverse(self.route("changelist")),
            "create_url_name": self.route("tmdb_create" if is_tmdb else "tvdb_create"),
            "tmdb_media_type": self.tmdb_media_type,
            "query": query,
            "mode": mode,
            "show_title_search": show_title_search,
            "show_id_search": show_id_search,
            "external_id": external_id,
            "year": year,
            "can_create": self.has_add_permission(request),
            "link_movie": link_movie,
            "movie_url": reverse(self.route("change"), args=[link_movie.pk]) if link_movie else "",
        }
        if relink_media is not None:
            context.update(
                relink_media=relink_media,
                movie_url=reverse(self.route("change"), args=[relink_media.pk]),
                relink_url_name=self.route("relink_confirm"),
                provider_code=provider,
                restore_url_name=self.route("relink_restore"),
            )
        target = link_movie or relink_media
        if target is not None and not request.GET:
            source = next(
                (card for card in target.provider_cards.all() if card.provider != provider),
                None,
            )
            if source is not None:
                context["query"] = (
                    translated_card_title((source,)) or source.original_title
                )[:200]
                premiere = getattr(source, "release_date", None) or getattr(source, "first_air_date", None)
                if premiere:
                    context["year"] = str(premiere.year)
        if query or external_id or year:
            try:
                language = metadata_language(request)
                context["metadata_language"] = language
                if external_id:
                    if not (
                        len(external_id) <= 10 and external_id.isascii() and external_id.isdecimal()
                        and 1 <= int(external_id) <= 2147483647
                    ):
                        raise ValidationError(_("Введите ID от 1 до 2147483647."))
                    context.update(results=[self.result_by_id(provider, int(external_id), language)], page=1)
                else:
                    if year and not (len(year) == 4 and year.isascii() and year.isdecimal() and year[0] != "0"):
                        raise ValidationError(_("Введите год от 1000 до 9999."))
                    if not query:
                        raise ValidationError(_("Введите название."))
                    year_filter = {"year": int(year)} if year else {}
                    if is_tmdb:
                        context.update(self.search_tmdb(query, page, language=language, **year_filter))
                    else:
                        context.update(results=self.search_tvdb(query, language=language, **year_filter), page=1)
                context["results"] = self.mark_existing_results(request, provider, context["results"])
            except ValidationError as error:
                context["error"] = error.message
            except (TMDBSearchError, TVDBError) as error:
                context["error"] = str(error)
        return TemplateResponse(request, "admin/catalog/media/tmdb_search.html", context)

    def result_by_id(self, provider, external_id, language):
        if self.tmdb_media_type == "movie":
            if provider == MetadataProvider.TMDB:
                card, translation = get_movie(external_id, language=language)
            else:
                card, translations = get_tvdb_movie(external_id)
                translation = translations.get(language) or translations.get("en") or {}
        elif provider == MetadataProvider.TMDB:
            card, translation = get_tv_show(external_id, language=language)
        else:
            card, translations = get_series(external_id)
            translation = translations.get(language) or translations.get("en") or {}
        premiere = card.get("first_air_date") or card.get("release_date")
        return {
            "id": external_id,
            "name": translation.get("title") or card["original_title"],
            "original_name": card["original_title"],
            "overview": translation.get("overview"),
            "first_air_date": premiere.isoformat() if premiere else "",
            "source_url": card.get("source_url"),
        }

    def mark_existing_results(self, request, provider, results):
        # Сверяем внешние ID в одном запросе. Названия могут совпадать у разных сериалов.
        # Check external IDs in one query. Different series can have the same title.
        cards = self.provider_card_model.objects.filter(
            provider=provider, external_id__in=[str(result["id"]) for result in results]
        )
        existing = dict(cards.values_list("external_id", f"{self.card_owner}_id"))
        visible = set(self.get_queryset(request).filter(pk__in=existing.values()).values_list("pk", flat=True))
        return [
            {
                **result,
                "exists": (media_id := existing.get(str(result["id"]))) is not None,
                "existing_url": reverse(self.route("change"), args=[media_id]) if media_id in visible else "",
            }
            for result in results
        ]

    def save_user_rating(self, request, form, object_id):
        form.save()
        self.message_user(request, _("Оценка обновлена."), level=messages.SUCCESS)
        return self.redirect_to_media(request, object_id)


class TVDBSeriesForm(BaseDialogForm):
    external_id = forms.IntegerField(
        label="TheTVDB ID",
        min_value=1,
        max_value=9223372036854775807,
        required=False,
        widget=UnfoldAdminBigIntegerFieldWidget,
        help_text=gettext_lazy(
            "Оставьте поле пустым, чтобы взять ID из связанной карточки или найти его через TMDB."
        ),
    )


@admin.register(TVShow)
class TVShowAdmin(MediaCompaniesAdminMixin, IMDbRatingAdminMixin, TMDBMediaAdmin):
    client_kind = MediaKind.TV_SHOW
    tvdb_search_title = gettext_lazy("Поиск сериалов в TheTVDB")
    search_tvdb = staticmethod(search_series)
    import_from_tvdb = staticmethod(create_tvdb_series)
    search_providers = (MetadataProvider.TMDB, MetadataProvider.TVDB)
    bulk_title = gettext_lazy("Полное обновление всех сериалов")
    bulk_empty = gettext_lazy("Нет сериалов с привязкой к этому провайдеру.")
    bulk_subject = gettext_lazy("Все сериалы")
    bulk_queued = gettext_lazy("Полное обновление сериалов поставлено в очередь.")
    @staticmethod
    def enqueue_bulk(provider, card_ids, language):
        return queue_provider_series_imports.delay(provider, card_ids, language)

    provider_card_model = TVShowProviderMetadata
    card_owner = "show"
    priority_setting = "tv_provider_priority"
    tmdb_media_type = "tv"
    search_tmdb = staticmethod(search_tv_shows)
    import_from_tmdb = staticmethod(import_tmdb_tv_show)
    refresh_from_tmdb = staticmethod(refresh_tmdb_tv_show)
    search_title = gettext_lazy("Поиск сериалов в TMDB")
    query_label = gettext_lazy("Название сериала")
    empty_results = gettext_lazy("Сериалы не найдены.")
    created_message = gettext_lazy("Карточка сериала создана.")
    existing_message = gettext_lazy("Карточка сериала уже существует.")
    actions_detail = (
        "set_user_rating", "show_credits", "viewing", "refresh_metacritic",
        {"title": "TMDB", "items": ["tmdb_link_by_imdb", "tmdb_import_full", "tmdb_refresh", "tmdb_load_seasons", "tmdb_relink"]},
        {"title": "TheTVDB", "items": ["tvdb_link_by_imdb", "tvdb_import", "tvdb_import_full", "tvdb_refresh", "tvdb_load_seasons", "tvdb_relink"]},
    )
    inlines = [TVShowProviderMetadataInline, SeasonWithEpisodesInline]
    list_sections = [TVShowSeasonsSection]
    list_display = (
        "display_title", "original_title", "status", "premiere", "season_count",
        "episode_count", "tmdb_rating", "media_imdb_rating", "my_rating",
    )

    @admin.display(description=TVShow._meta.verbose_name, ordering="sort_title")
    def display_title(self, media):
        return str(media)

    @staticmethod
    def provider_sort_fields(cards, tmdb):
        status = Subquery(cards.exclude(status="").values("status")[:1])
        return {
            "sort_status": Lower(Case(
                *(
                    When(Exact(status, Value(code)), then=Value(str(label)))
                    for code, label in TVShowProviderMetadata.Status.choices
                ),
                default=status,
                output_field=TextField(),
            )),
            "sort_premiere": Subquery(cards.filter(first_air_date__isnull=False).values("first_air_date")[:1]),
            "sort_season_count": Subquery(tmdb.values("season_count")[:1]),
            "sort_episode_count": Subquery(tmdb.values("episode_count")[:1]),
        }

    def get_urls(self):
        return [
            path(
                "omdb-ratings/refresh/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.refresh_all_omdb_ratings)),
                name="catalog_tvshow_refresh_all_omdb_ratings",
            ),
        ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        context = dict(extra_context or {})
        if self.has_change_permission(request):
            context["omdb_bulk_action"] = {
                "path": reverse(self.route("refresh_all_omdb_ratings")),
                "title": _("Обновить оценки всех сериалов через OMDb"),
                "icon": "sync",
            }
        return super().changelist_view(request, context)

    def refresh_all_omdb_ratings(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        ids = sorted({
            imdb_id for show in self.get_queryset(request).select_related("item__imdb_card")
            if self.has_change_permission(request, show) and (imdb_id := linked_imdb_id(show))
        })
        list_url = reverse(self.route("changelist"))
        title = _("Обновить оценки всех сериалов через OMDb")
        if request.method == "POST":
            if ids:
                try:
                    result = refresh_series_omdb_ratings.delay(ids, metadata_language(request))
                except (OperationalError, RedisError):
                    self.message_user(request, _("Очередь импорта недоступна. Проверьте подключение к Redis."), messages.ERROR)
                else:
                    track_import(request, result, "OMDb", self.bulk_subject)
                    self.message_user(request, _("Импорт поставлен в очередь."), messages.SUCCESS, extra_tags="import-queued")
            return redirect(list_url)
        return TemplateResponse(request, "admin/catalog/media/full_import_all.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "title": title,
            "list_url": list_url, "count": len(ids),
            "empty_message": _("Нет сериалов с IMDb ID."),
            "bulk_description": _("Запросить оценки Metacritic и Rotten Tomatoes через OMDb."),
        })

    def can_import_all(self, request, provider):
        return (
            self.has_change_permission(request)
            and request.user.has_perm("catalog.add_season")
            and request.user.has_perm("catalog.add_episode")
        )

    @staticmethod
    def bulk_description(provider):
        return _("В фоне обновить карточки, сезоны и эпизоды этих сериалов.")

    def get_changelist(self, request, **kwargs):
        return TVShowChangeList

    @admin.display(description=gettext_lazy("Статус сериала"), ordering="sort_status")
    def status(self, show):
        return next((card.get_status_display() for card in show.provider_cards.all() if card.status), None)

    @admin.display(description=gettext_lazy("Дата премьеры"), ordering="sort_premiere")
    def premiere(self, show):
        return next((card.first_air_date for card in show.provider_cards.all() if card.first_air_date), None)

    @admin.display(description=gettext_lazy("Количество сезонов"), ordering="sort_season_count")
    def season_count(self, show):
        return getattr(self.tmdb_card(show), "season_count", None)

    @admin.display(description=gettext_lazy("Количество эпизодов"), ordering="sort_episode_count")
    def episode_count(self, show):
        return getattr(self.tmdb_card(show), "episode_count", None)

    @action(
        description=gettext_lazy("Оценить сериал"),
        permissions=["set_user_rating"],
        url_path="user-rating",
        icon="star",
        dialog={
            "title": gettext_lazy("Оценить сериал"),
            "form_class": UserRatingForm,
            "form_submit_text": gettext_lazy("Сохранить"),
        },
    )
    def set_user_rating(self, request, form, object_id):
        return self.save_user_rating(request, form, object_id)

    @action(
        description=gettext_lazy("Полный импорт из TMDB"),
        permissions=["tmdb_load_episodes"],
        url_path="tmdb-full-import",
        icon="sync",
        dialog={
            "title": gettext_lazy("Полный импорт из TMDB"),
            "description": gettext_lazy("В фоне обновить карточку и загрузить сезоны и эпизоды."),
            "form_submit_text": gettext_lazy("Запустить импорт"),
        },
    )
    def tmdb_import_full(self, request, form, object_id):
        return self.queue_full_import(request, object_id, MetadataProvider.TMDB)

    def has_tmdb_load_episodes_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_episode")
            and self.has_tmdb_load_seasons_permission(request, object_id)
        )

    def has_tvdb_load_episodes_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_episode")
            and self.has_tvdb_load_seasons_permission(request, object_id)
        )

    @action(
        description=gettext_lazy("Полный импорт из TheTVDB"),
        permissions=["tvdb_load_episodes"],
        url_path="tvdb-full-import",
        icon="sync",
        dialog={
            "title": gettext_lazy("Полный импорт из TheTVDB"),
            "description": gettext_lazy("В фоне обновить карточку и загрузить сезоны и эпизоды."),
            "form_submit_text": gettext_lazy("Запустить импорт"),
        },
    )
    def tvdb_import_full(self, request, form, object_id):
        return self.queue_full_import(request, object_id, MetadataProvider.TVDB)

    def queue_full_import(self, request, object_id, provider):
        card = get_object_or_404(TVShowProviderMetadata, show_id=object_id, provider=provider)
        try:
            result = enqueue_series_import(card, metadata_language(request))
        except (OperationalError, RedisError):
            self.message_user(
                request, _("Очередь импорта недоступна. Проверьте подключение к Redis."),
                level=messages.ERROR,
            )
        else:
            track_import(request, result, card.get_provider_display(), card.show)
            self.message_user(
                request, _("Импорт поставлен в очередь."), level=messages.SUCCESS, extra_tags="import-queued",
            )
        return self.redirect_to_media(request, object_id)

    def has_tmdb_load_seasons_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_season")
            and self.has_tmdb_refresh_permission(request, object_id)
        )

    @action(
        description=gettext_lazy("Загрузить сезоны TMDB"),
        permissions=["tmdb_load_seasons"],
        url_path="tmdb-seasons",
        icon="video_library",
        dialog={
            "title": gettext_lazy("Загрузить сезоны TMDB"),
            "description": gettext_lazy("Загрузить список сезонов и их переводы из TMDB."),
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tmdb_load_seasons(self, request, form, object_id):
        return self.run_tmdb_action(
            request, object_id, import_tmdb_seasons, _("Сезоны TMDB загружены.")
        )

    def has_tvdb_import_permission(self, request, object_id=None):
        show = self.get_object(request, object_id) if object_id else None
        return (
            show is not None
            and self.has_change_permission(request, show)
            and not any(card.provider == MetadataProvider.TVDB for card in show.provider_cards.all())
        )

    @action(
        description=gettext_lazy("Привязать TheTVDB"),
        permissions=["tvdb_import"],
        url_path="tvdb-import",
        icon="link",
        dialog={
            "title": gettext_lazy("Привязать TheTVDB"),
            "form_class": TVDBSeriesForm,
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tvdb_import(self, request, form, object_id):
        show = get_object_or_404(TVShow, pk=object_id)
        try:
            import_tvdb_series(show, external_id=form.cleaned_data["external_id"])
        except (TVDBError, TMDBSearchError) as error:
            self.message_user(request, str(error), level=messages.ERROR)
        else:
            self.message_user(request, _("Карточка TheTVDB сохранена."), level=messages.SUCCESS)
        return self.redirect_to_media(request, object_id)

    def has_tvdb_refresh_permission(self, request, object_id=None):
        show = self.get_object(request, object_id) if object_id else None
        return (
            show is not None
            and self.has_change_permission(request, show)
            and any(card.provider == MetadataProvider.TVDB for card in show.provider_cards.all())
        )

    @action(
        description=gettext_lazy("Обновить карточку TheTVDB"),
        permissions=["tvdb_refresh"],
        url_path="tvdb-refresh",
        icon="refresh",
        dialog={
            "title": gettext_lazy("Обновить карточку TheTVDB"),
            "description": gettext_lazy("Загрузить метаданные на русском, украинском и английском."),
            "form_submit_text": gettext_lazy("Обновить"),
        },
    )
    def tvdb_refresh(self, request, form, object_id):
        return self.run_tvdb_action(
            request, object_id,
            lambda card: import_tvdb_series(card.show, external_id=int(card.external_id)),
            _("Карточка TheTVDB обновлена."),
        )

    def has_tvdb_load_seasons_permission(self, request, object_id=None):
        return (
            request.user.has_perm("catalog.add_season")
            and self.has_tvdb_refresh_permission(request, object_id)
        )

    @action(
        description=gettext_lazy("Загрузить сезоны TheTVDB"),
        permissions=["tvdb_load_seasons"],
        url_path="tvdb-seasons",
        icon="video_library",
        dialog={
            "title": gettext_lazy("Загрузить сезоны TheTVDB"),
            "description": gettext_lazy("Загрузить сезоны TheTVDB в эфирном порядке."),
            "form_submit_text": gettext_lazy("Загрузить"),
        },
    )
    def tvdb_load_seasons(self, request, form, object_id):
        return self.run_tvdb_action(
            request, object_id, import_tvdb_seasons, _("Сезоны TheTVDB загружены.")
        )

    def run_tvdb_action(self, request, object_id, operation, success_message):
        card = get_object_or_404(
            TVShowProviderMetadata, show_id=object_id, provider=MetadataProvider.TVDB
        )
        try:
            operation(card)
        except TVDBError as error:
            self.message_user(request, str(error), level=messages.ERROR)
        else:
            self.message_user(request, success_message, level=messages.SUCCESS)
        return self.redirect_to_media(request, object_id)


@admin.register(Movie)
class MovieAdmin(MediaCompaniesAdminMixin, IMDbRatingAdminMixin, TMDBMediaAdmin):
    client_kind = MediaKind.MOVIE
    search_providers = (MetadataProvider.TMDB, MetadataProvider.TVDB)
    tvdb_search_title = gettext_lazy("Поиск фильмов в TheTVDB")
    search_tvdb = staticmethod(search_tvdb_movies)
    import_from_tvdb = staticmethod(import_tvdb_movie)
    bulk_title = gettext_lazy("Полное обновление всех фильмов")
    bulk_empty = gettext_lazy("Нет фильмов с привязкой к этому провайдеру.")
    bulk_subject = gettext_lazy("Все фильмы")
    bulk_queued = gettext_lazy("Полное обновление фильмов поставлено в очередь.")

    @staticmethod
    def bulk_description(provider):
        return _("В фоне обновить метаданные и переводы этих фильмов.")

    @staticmethod
    def enqueue_bulk(provider, card_ids, language):
        return queue_movie_imports.delay(card_ids, language, provider)

    provider_card_model = MovieProviderMetadata
    card_owner = "movie"
    priority_setting = "movie_provider_priority"
    tmdb_media_type = "movie"
    search_tmdb = staticmethod(search_movies)
    import_from_tmdb = staticmethod(import_tmdb_movie)
    refresh_from_tmdb = staticmethod(refresh_tmdb_movie)
    search_title = gettext_lazy("Поиск фильмов в TMDB")
    query_label = gettext_lazy("Название фильма")
    empty_results = gettext_lazy("Фильмы не найдены.")
    created_message = gettext_lazy("Карточка фильма создана.")
    existing_message = gettext_lazy("Карточка фильма уже существует.")
    actions_detail = (
        "set_user_rating", "show_credits", "viewing", "refresh_metacritic",
        {"title": "TMDB", "items": ["tmdb_link_by_imdb", "tmdb_refresh", "tmdb_relink"]},
        {"title": "TheTVDB", "items": ["tvdb_link_by_imdb", "tvdb_link_movie", "tvdb_refresh_movie", "tvdb_relink"]},
    )
    inlines = [MovieProviderMetadataInline]
    list_display = (
        "display_title", "original_title", "premiere", "runtime", "tmdb_rating", "media_imdb_rating", "my_rating",
    )

    @admin.display(description=Movie._meta.verbose_name, ordering="sort_title")
    def display_title(self, media):
        return str(media)

    @staticmethod
    def provider_sort_fields(cards, tmdb):
        return {
            "sort_premiere": Subquery(cards.filter(release_date__isnull=False).values("release_date")[:1]),
            "sort_runtime": Subquery(cards.filter(runtime__isnull=False).values("runtime")[:1]),
        }

    def has_tvdb_link_movie_permission(self, request, object_id=None):
        movie = self.get_object(request, object_id) if object_id else None
        return (
            movie is not None and self.has_change_permission(request, movie)
            and not any(card.provider == MetadataProvider.TVDB for card in movie.provider_cards.all())
        )

    def has_tvdb_refresh_movie_permission(self, request, object_id=None):
        movie = self.get_object(request, object_id) if object_id else None
        return (
            movie is not None and self.has_change_permission(request, movie)
            and any(card.provider == MetadataProvider.TVDB for card in movie.provider_cards.all())
        )

    def get_urls(self):
        return [
            path(
                "<uuid:object_id>/tvdb-search/<int:external_id>/link/",
                self.admin_site.admin_view(require_POST(self.tvdb_link_result)),
                name="catalog_movie_tvdb_link_result",
            ),
        ] + super().get_urls()

    @action(
        description=gettext_lazy("Поиск в TheTVDB"), permissions=["tvdb_link_movie"],
        url_path="tvdb-search", icon="search",
    )
    def tvdb_link_movie(self, request, object_id):
        movie = get_object_or_404(self.get_queryset(request), pk=object_id)
        return self.provider_search(request, MetadataProvider.TVDB, link_movie=movie)

    def tvdb_link_result(self, request, object_id, external_id):
        if not self.has_tvdb_link_movie_permission(request, object_id):
            raise PermissionDenied
        if not 1 <= external_id <= 2147483647:
            raise Http404
        return self.save_tvdb_movie(request, object_id, external_id, from_search=True)

    @action(
        description=gettext_lazy("Обновить карточку TheTVDB"), permissions=["tvdb_refresh_movie"],
        url_path="tvdb-refresh", icon="refresh",
        dialog={
            "title": gettext_lazy("Обновить карточку TheTVDB"),
            "form_submit_text": gettext_lazy("Обновить"),
        },
    )
    def tvdb_refresh_movie(self, request, form, object_id):
        card = get_object_or_404(MovieProviderMetadata, movie_id=object_id, provider=MetadataProvider.TVDB)
        return self.save_tvdb_movie(request, object_id, int(card.external_id))

    def save_tvdb_movie(self, request, object_id, external_id, *, from_search=False):
        movie = get_object_or_404(Movie, pk=object_id)
        try:
            import_tvdb_movie(external_id, movie=movie)
        except TVDBError as error:
            self.message_user(request, str(error), messages.ERROR)
            if from_search:
                search_url = reverse(self.route("tvdb_link_movie"), args=[object_id])
                return redirect(f"{search_url}?{urlencode({'external_id': external_id, 'mode': 'id'})}")
        else:
            self.message_user(request, _("Карточка TheTVDB сохранена."), messages.SUCCESS)
        return self.redirect_to_media(request, object_id)

    @admin.display(description=gettext_lazy("Дата премьеры"), ordering="sort_premiere")
    def premiere(self, movie):
        return next((card.release_date for card in movie.provider_cards.all() if card.release_date), None)

    @admin.display(description=gettext_lazy("Длительность, мин"), ordering="sort_runtime")
    def runtime(self, movie):
        return next((card.runtime for card in movie.provider_cards.all() if card.runtime is not None), None)

    @action(
        description=gettext_lazy("Оценить"),
        permissions=["set_user_rating"],
        url_path="user-rating",
        icon="star",
        dialog={
            "title": gettext_lazy("Оценить фильм"),
            "form_class": UserRatingForm,
            "form_submit_text": gettext_lazy("Сохранить"),
        },
    )
    def set_user_rating(self, request, form, object_id):
        return self.save_user_rating(request, form, object_id)

@admin.register(SiteSettings)
class SiteSettingsAdmin(SingletonModelAdmin, ModelAdmin):
    form = SiteSettingsForm
    change_form_outer_after_template = "admin/catalog/media/imdb_index_settings.html"
    conditional_fields = {
        "banner_dimming_start": "banner_dimming_enabled",
        "banner_dimming_strength": "banner_dimming_enabled",
        "banner_blur_start": "banner_blur_enabled",
        "banner_blur_radius": "banner_blur_enabled",
    }
    fieldsets = (
        (None, {"fields": (
            "default_interface_language", "default_metadata_language", "rating_scale",
            "movie_provider_priority", "tv_provider_priority", "auto_refresh_person",
            "show_watched_in_continue_watching", "hide_untitled_season_zero",
            "recent_episode_date",
            "collapse_recent_season_episodes",
            "recent_season_interval_minutes",
            "calendar_use_tvmaze",
        )}),
        (gettext_lazy("Баннеры"), {"fields": (
            "banner_dimming_enabled", "banner_dimming_start", "banner_dimming_strength",
            "banner_blur_enabled", "banner_blur_start", "banner_blur_radius",
            "banner_full_dimming", "banner_full_blur",
            "banner_badge_shadow", "banner_overview_shadow", "banner_overview_font_size",
        )}),
        (gettext_lazy("Ключи провайдеров"), {"fields": (
            "tmdb_read_access_token", "clear_tmdb_read_access_token",
            "tvdb_api_key", "clear_tvdb_api_key", "tvdb_pin", "clear_tvdb_pin",
            "omdb_api_key", "clear_omdb_api_key",
        )}),
        ("Jellyfin", {"fields": (
            "jellyfin_base_url", "jellyfin_api_key", "clear_jellyfin_api_key",
            "jellyfin_sync_unwatched", "jellyfin_sync_watched",
            "jellyfin_webhook_logging",
        )}),
    )

    def get_urls(self):
        return [
            path(
                "jellyfin-webhook-log/",
                self.admin_site.admin_view(require_http_methods(["GET"])(self.jellyfin_webhook_log)),
                name="catalog_sitesettings_jellyfin_webhook_log",
            ),
            path(
                "clear-jellyfin-webhook-log/",
                self.admin_site.admin_view(require_POST(self.clear_jellyfin_webhook_log)),
                name="catalog_sitesettings_clear_jellyfin_webhook_log",
            ),
            path(
                "refresh-imdb-index/",
                self.admin_site.admin_view(require_POST(self.refresh_imdb_index)),
                name="catalog_sitesettings_refresh_imdb_index",
            ),
            path(
                "refresh-imdb-ratings/",
                self.admin_site.admin_view(require_POST(self.refresh_imdb_ratings)),
                name="catalog_sitesettings_refresh_imdb_ratings",
            ),
            path(
                "import-jellyfin-viewing/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.import_jellyfin_viewing)),
                name="catalog_sitesettings_import_jellyfin_viewing",
            ),
            path(
                "import-jellyfin-library/",
                self.admin_site.admin_view(require_POST(self.import_jellyfin_library)),
                name="catalog_sitesettings_import_jellyfin_library",
            ),
        ] + super().get_urls()

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        context["can_refresh_imdb"] = (
            obj is not None and self.has_change_permission(request, obj)
        )
        context["can_import_jellyfin"] = context["can_refresh_imdb"] and request.user.has_perms(
            ["catalog.add_movie", "catalog.change_movie", "catalog.add_tvshow", "catalog.change_tvshow"]
        )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def jellyfin_webhook_log(self, request):
        obj = self.get_object(request, str(self.singleton_instance_id))
        if obj is None or not self.has_change_permission(request, obj):
            raise PermissionDenied
        entries = JellyfinWebhookLog.objects.order_by("-received_at", "-pk")
        event_types = sorted((*LIBRARY_EVENTS, *PLAYBACK_EVENTS))
        event = request.GET.get("event", "")
        if event == "unknown":
            entries = entries.filter(event="")
        elif event in event_types:
            entries = entries.filter(event=event)
        else:
            event = ""
        return TemplateResponse(request, "admin/catalog/media/jellyfin_webhook_log.html", {
            **self.admin_site.each_context(request),
            "title": _("Журнал вебхуков Jellyfin"),
            "page": Paginator(entries, 100).get_page(request.GET.get("page")),
            "event_types": event_types,
            "selected_event": event,
        })

    def clear_jellyfin_webhook_log(self, request):
        obj = self.get_object(request, str(self.singleton_instance_id))
        if obj is None or not self.has_change_permission(request, obj):
            raise PermissionDenied
        with transaction.atomic():
            settings = SiteSettings.objects.select_for_update().get(pk=obj.pk)
            JellyfinWebhookLog.objects.all().delete()
            settings.jellyfin_webhook_log_cleared_at = timezone.now()
            settings.save(update_fields=["jellyfin_webhook_log_cleared_at"])
        self.message_user(request, _("Журнал вебхуков Jellyfin очищен."), messages.SUCCESS)
        return redirect("admin:catalog_sitesettings_change")

    def refresh_imdb_index(self, request):
        return self.queue_settings_import(request, rebuild_imdb_search_index, _("Поисковый индекс"))

    def refresh_imdb_ratings(self, request):
        return self.queue_settings_import(request, refresh_imdb_ratings, _("Рейтинги IMDb"))

    def import_jellyfin_library(self, request):
        if not request.user.has_perms(
            ["catalog.add_movie", "catalog.change_movie", "catalog.add_tvshow", "catalog.change_tvshow"]
        ):
            raise PermissionDenied
        return self.queue_settings_import(
            request, refresh_jellyfin_library, _("Фильмы и сериалы"), "Jellyfin", (request.LANGUAGE_CODE,), bulk=True,
        )

    def import_jellyfin_viewing(self, request):
        obj = self.get_object(request, str(self.singleton_instance_id))
        if obj is None or not self.has_change_permission(request, obj):
            raise PermissionDenied
        try:
            profiles = jellyfin_profiles(obj)
        except JellyfinImportError as error:
            self.message_user(request, str(error), messages.ERROR)
            url = reverse("admin:catalog_sitesettings_change")
            if request.headers.get("HX-Request") == "true":
                return HttpResponse(headers={"HX-Redirect": url})
            return redirect(url)

        users = get_user_model().objects.filter(is_active=True)
        if not request.user.is_superuser:
            users = users.filter(pk=request.user.pk)

        form = forms.Form(request.POST if request.method == "POST" else None)
        form.fields["profile"] = forms.ChoiceField(
            label=_("Профиль Jellyfin"), choices=profiles,
            initial=profiles[0][0] if len(profiles) == 1 else None,
        )
        form.fields["user"] = forms.ModelChoiceField(
            label=_("Аккаунт KinoVuzol"), queryset=users, initial=request.user,
        )
        form.fields["types"] = forms.MultipleChoiceField(
            label=_("Типы контента"), choices=[("Movie", _("Фильмы")), ("Episode", _("Эпизоды сериалов"))],
            initial=["Movie", "Episode"], widget=forms.CheckboxSelectMultiple,
        )
        title = _("Импортировать просмотры из Jellyfin")
        if form.is_valid():
            selection = form.cleaned_data
            return self.queue_settings_import(
                request, refresh_jellyfin_viewing, _("Просмотры"), "Jellyfin",
                (selection["profile"], str(selection["user"].pk), selection["types"], request.LANGUAGE_CODE),
            )
        template = "admin/catalog/media/jellyfin_viewing.html"
        if request.headers.get("HX-Request") == "true":
            template = "admin/catalog/media/jellyfin_viewing_dialog.html"
        return TemplateResponse(request, template, {
            **self.admin_site.each_context(request), "title": title, "form": form,
        })

    def queue_settings_import(self, request, task, title, provider="IMDb", args=(), *, bulk=False):
        obj = self.get_object(request, str(self.singleton_instance_id))
        if obj is None or not self.has_change_permission(request, obj):
            raise PermissionDenied
        try:
            result = task.delay(*args)
        except (OperationalError, RedisError):
            self.message_user(
                request, _("Очередь импорта недоступна. Проверьте подключение к Redis."),
                messages.ERROR,
            )
        else:
            track_import(request, result, provider, title, bulk=bulk)
            self.message_user(
                request, _("Импорт поставлен в очередь."), messages.SUCCESS, extra_tags="import-queued",
            )
        url = reverse("admin:catalog_sitesettings_change")
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    @method_decorator(sensitive_post_parameters())
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        # Форма админки уже выполняется в транзакции. Берём свежие значения под
        # блокировкой, чтобы параллельное сохранение настроек не затёрло ключи.
        # The admin form already runs in a transaction. Lock and reload the current settings
        # to prevent concurrent saves from overwriting credentials.
        current = SiteSettings.objects.using(obj._state.db).select_for_update().get(pk=obj.pk)
        credentials = current.provider_credentials.copy()
        for name, value in form.credential_updates.items():
            if value is None:
                credentials.pop(name, None)
            else:
                credentials[name] = value
        obj.provider_credentials = credentials
        obj.jellyfin_webhook_log_cleared_at = current.jellyfin_webhook_log_cleared_at
        super().save_model(request, obj, form, change)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, ArrayField):
            # Убираем пробелы после запятых при вводе. Коды проверяются по choices модели.
            # Trim spaces after commas. The model's choices validate provider codes.
            kwargs["base_field"] = forms.CharField()
            kwargs["widget"] = ProviderPriorityWidget(db_field.base_field.choices)
            kwargs["help_text"] = gettext_lazy(
                "Перетащите провайдеров в нужном порядке. Первый источник имеет высший приоритет."
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)
