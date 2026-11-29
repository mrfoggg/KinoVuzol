from urllib.parse import urlencode, urlsplit

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db import transaction
from django.db.models import Count, Field, Func, Q
from django.db.models.functions import Coalesce
from django.template.response import TemplateResponse
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import get_language, gettext, gettext_lazy as _
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminRadioSelectWidget

from . import tmdb, tvdb
from .filmography import local_filmography_media
from .filmography_refresh import refresh_person_filmography
from .imdb_admin import IMDbSearchAdminMixin
from .imdb_ids import imdb_link
from .models import (
    CastCredit, Episode, FilmographyCredit, FilmographyWork, IMDbCatalogCard, MetadataProvider, Movie, Person,
    PersonFavorite, PersonProviderMetadata, Season,
)


class FilmographyLoadForm(BaseDialogForm):
    provider = forms.ChoiceField(label=_("Провайдер"), widget=UnfoldAdminRadioSelectWidget)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        providers = set(
            PersonProviderMetadata.objects.filter(person_id=self.object_id).values_list("provider", flat=True)
        )
        self.fields["provider"].choices = [
            ("all", _("Все привязанные провайдеры")),
            *((value, label) for value, label in MetadataProvider.choices if value in providers),
        ]
        self.fields["provider"].initial = "all"


def person_thumbnail(person):
    cards = sorted(person.provider_cards.all(), key=lambda card: card.provider != MetadataProvider.TMDB)
    return next((photo for card in cards if (photo := person_photo(card, 40))), None)


def person_photo(card, size):
    # Показываем только изображения с домена, разрешённого для данного провайдера.
    # Only display images hosted on the domain allowed for the provider.
    hosts = {MetadataProvider.TMDB: "image.tmdb.org", MetadataProvider.TVDB: "artworks.thetvdb.com"}
    try:
        url = urlsplit(card.photo_url)
    except ValueError:
        return None
    host = hosts.get(card.provider)
    if not host or url.scheme != "https" or url.netloc != host or not url.path:
        return None
    large_url = card.photo_url
    if card.provider == MetadataProvider.TMDB and url.path.startswith("/t/p/"):
        # В адресе TMDB размер задаётся отдельным сегментом пути.
        # TMDB puts the image size in a separate path segment.
        parts = url.path.split("/", 4)
        if len(parts) == 5:
            parts[3] = "original"
            large_url = url._replace(path="/".join(parts)).geturl()
    return render_to_string("admin/catalog/media/image_preview.html", {
        "thumbnail_url": card.photo_url,
        "large_url": large_url,
        "name": card.name,
        "size": size,
        "open_label": _("Увеличить фото: %(name)s") % {"name": card.name},
        "close_label": _("Закрыть фото"),
    })



class PersonProviderInline(TabularInline):
    model = PersonProviderMetadata
    fields = readonly_fields = ("provider", "external_id", "name", "imdb", "photo")
    extra = 0
    can_delete = False

    @admin.display(description=_("IMDb ID"))
    def imdb(self, card):
        return imdb_link(card, person=True)

    @admin.display(description=_("Фото"))
    def photo(self, card):
        return person_photo(card, 96)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Person)
class PersonAdmin(IMDbSearchAdminMixin, ModelAdmin):
    imdb_person_search = True
    change_list_template = "admin/catalog/media/imdb_search_list.html"
    list_display = ("name", "photo", "provider_list", "crew_count", "acting_count", "role_count")
    search_fields = ("name", "provider_cards__name", "provider_cards__external_id")
    ordering = ("name", "pk")
    actions = ("merge_selected",)
    actions_detail = ("refresh_imdb_ids", "load_filmography")
    inlines = [PersonProviderInline]
    change_form_template = "admin/catalog/person/change_form.html"

    def has_load_filmography_permission(self, request, object_id=None):
        person = self.get_object(request, object_id) if object_id else None
        return (
            person is not None and self.has_change_permission(request, person)
            and person.provider_cards.filter(provider__in=MetadataProvider.values).exists()
        )

    @action(
        description=_("Загрузить фильмографию"), permissions=["load_filmography"], icon="download",
        dialog={
            "title": _("Загрузить фильмографию"), "form_class": FilmographyLoadForm,
            "form_submit_text": _("Загрузить"),
        },
    )
    def load_filmography(self, request, form, object_id):
        person = get_object_or_404(Person, pk=object_id)
        selection = form.cleaned_data["provider"]
        provider = selection if selection != "all" else None
        cards = list(person.provider_cards.filter(provider__in=[provider] if provider else MetadataProvider.values))
        if not cards:
            self.message_user(request, gettext("У человека нет карточки выбранного провайдера."), messages.WARNING)
        refresh_person_filmography(request, cards)
        url = reverse("admin:catalog_person_change", args=[person.pk], current_app=self.admin_site.name)
        if provider:
            url += "?" + urlencode({"filmography_provider": provider})
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    def has_refresh_imdb_ids_permission(self, request, object_id=None):
        person = self.get_object(request, object_id) if object_id else None
        return (
            person is not None and self.has_change_permission(request, person)
            and request.user.has_perm("catalog.change_personprovidermetadata")
            and person.provider_cards.exists()
        )

    @action(
        description=_("Загрузить IMDb ID"), permissions=["refresh_imdb_ids"], icon="download",
        dialog={"title": _("Загрузить IMDb ID"), "form_submit_text": _("Загрузить")},
    )
    def refresh_imdb_ids(self, request, form, object_id):
        person = get_object_or_404(Person, pk=object_id)
        found = set()
        for card in person.provider_cards.all():
            lookup = tmdb.get_person_imdb_id if card.provider == MetadataProvider.TMDB else tvdb.get_person_imdb_id
            try:
                imdb_id = lookup(int(card.external_id))
            except (tmdb.TMDBSearchError, tvdb.TVDBError) as error:
                self.message_user(request, f"{card.get_provider_display()} · {error}", messages.ERROR)
                continue
            if person.provider_cards.filter(pk=card.pk, external_id=card.external_id).update(imdb_id=imdb_id):
                if imdb_id:
                    found.add(imdb_id)
                else:
                    self.message_user(
                        request, gettext("%(provider)s не вернул IMDb ID.") % {"provider": card.get_provider_display()},
                        messages.WARNING,
                    )
        if len(found) > 1:
            self.message_user(request, gettext("Карточки содержат разные IMDb ID."), messages.WARNING)
        elif found:
            self.message_user(request, gettext("IMDb ID обновлены."), messages.SUCCESS)
        url = reverse("admin:catalog_person_change", args=[person.pk])
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    def has_merge_permission(self, request):
        return (
            self.has_change_permission(request)
            and self.has_delete_permission(request)
            and request.user.has_perm("catalog.change_personprovidermetadata")
        )

    @admin.action(description=_("Объединить выбранных людей"), permissions=["merge"])
    def merge_selected(self, request, queryset):
        # Объединяем только явно отмеченные строки, включая выбор на текущей странице.
        # Merge only explicitly selected rows, including selections on the current page.
        selected = request.POST.getlist(ACTION_CHECKBOX_NAME)
        people = list(queryset.filter(pk__in=selected).prefetch_related("provider_cards"))
        if len(people) < 2:
            self.message_user(request, gettext("Выберите хотя бы двух людей."), messages.WARNING)
            return None

        target_id = request.POST.get("merge_target")
        if request.POST.get("confirm_merge") == "1":
            if target_id not in {str(person.pk) for person in people}:
                self.message_user(request, gettext("Выберите карточку, которую нужно оставить."), messages.ERROR)
            elif set(selected) != {str(person.pk) for person in people}:
                self.message_user(request, gettext("Список выбранных карточек изменился. Повторите выбор."), messages.ERROR)
                return redirect(request.get_full_path())
            else:
                with transaction.atomic():
                    ids = [person.pk for person in people]
                    locked = list(Person.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
                    cards = PersonProviderMetadata.objects.filter(person_id__in=ids)
                    identities = list(cards.select_for_update().order_by("pk").values_list("provider", "imdb_id"))
                    providers = [provider for provider, _imdb_id in identities]
                    imdb_cards = IMDbCatalogCard.objects.select_for_update().filter(person_id__in=ids)
                    imdb_ids = {imdb_id for _provider, imdb_id in identities if imdb_id}
                    imdb_ids.update(imdb_cards.values_list("imdb_id", flat=True))
                    if len(locked) != len(ids):
                        self.message_user(request, gettext("Список выбранных карточек изменился. Повторите выбор."), messages.ERROR)
                    elif len(imdb_ids) > 1:
                        self.message_user(request, gettext("Карточки содержат разные IMDb ID."), messages.ERROR)
                    elif len(providers) != len(set(providers)):
                        self.message_user(request, gettext("У выбранных людей есть карточки одного провайдера. Объединение отменено."), messages.ERROR)
                    else:
                        # Сохраняем ID карточек провайдеров. Титры и архивные снимки ссылаются на эти ID.
                        # Keep provider card IDs because credits and archived snapshots reference them.
                        cards.exclude(person_id=target_id).update(person_id=target_id)
                        imdb_cards.exclude(person_id=target_id).update(person_id=target_id)
                        # После объединения сохраняем избранное и самую раннюю дату добавления.
                        # Keep favorites and their earliest added date when merging people.
                        favorites = PersonFavorite.objects.filter(person_id__in=ids).exclude(person_id=target_id)
                        for favorite in favorites.order_by("added_at", "pk"):
                            target, _created = PersonFavorite.objects.get_or_create(
                                user_id=favorite.user_id, person_id=target_id,
                            )
                            if favorite.added_at < target.added_at:
                                PersonFavorite.objects.filter(pk=target.pk).update(added_at=favorite.added_at)
                        Person.objects.filter(pk__in=ids).exclude(pk=target_id).delete()
                        self.message_user(request, gettext("Карточки людей объединены."), messages.SUCCESS)
                        return redirect(reverse("admin:catalog_person_change", args=[target_id]))
                return redirect(request.get_full_path())

        return TemplateResponse(request, "admin/catalog/person/merge.html", {
            **self.admin_site.each_context(request),
            "title": _("Объединить выбранных людей"),
            "opts": self.model._meta,
            "people": people,
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
        })

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.resolver_match and request.resolver_match.url_name == "catalog_person_changelist":
            credits = "provider_cards__cast_credits"
            acting = Q(**{f"{credits}__job": ""})
            # Сезоны и эпизоды относятся к сериалу. Считаем пары из медиаобъекта и имени персонажа.
            # Seasons and episodes belong to their series. Count unique pairs of media item and character name.
            production = Coalesce(
                f"{credits}__movie_card__movie_id",
                f"{credits}__show_card__show_id",
                f"{credits}__season_card__season__show_id",
                f"{credits}__episode_card__episode__season__show_id",
            )
            return queryset.prefetch_related("provider_cards").annotate(
                crew_total=Count(credits, distinct=True, filter=~Q(**{f"{credits}__job": ""})),
                acting_total=Count(credits, distinct=True, filter=acting),
                role_total=Count(
                    Func(production, f"{credits}__character", function="ROW", output_field=Field()),
                    distinct=True, filter=acting & ~Q(**{f"{credits}__character": ""}),
                ),
            )
        return queryset

    @admin.display(description=_("Фото"))
    def photo(self, person):
        return person_thumbnail(person)

    @admin.display(description=_("Провайдеры"))
    def provider_list(self, person):
        return ", ".join(card.get_provider_display() for card in person.provider_cards.all())

    @admin.display(description=_("Записи в титрах съёмочной группы"), ordering="crew_total")
    def crew_count(self, person):
        return person.crew_total

    @admin.display(description=_("Записи в актёрских титрах"), ordering="acting_total")
    def acting_count(self, person):
        return person.acting_total

    @admin.display(description=_("Количество ролей"), ordering="role_total")
    def role_count(self, person):
        return person.role_total

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "imdb_catalog_link") if obj and hasattr(obj, "imdb_card") else fields

    @admin.display(description=_("IMDb ID"))
    def imdb_catalog_link(self, person):
        return imdb_link(person.imdb_card, person=True)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None:
            provider = request.GET.get("filmography_provider")
            if provider not in MetadataProvider.values:
                provider = ""
            context["filmography_provider"] = provider
            context["filmography_providers"] = MetadataProvider.choices
            library_filters = (
                ("", _("Все работы")),
                ("linked", _("В библиотеке KinoVuzol")),
                ("unlinked", _("Вне библиотеки KinoVuzol")),
            )
            library = request.GET.get("filmography_library", "")
            if library not in dict(library_filters):
                library = ""
            context["filmography_library"] = library
            context["filmography_library_filters"] = library_filters
            context["filmography"] = self.render_filmography(request, obj)
            context["external_filmography"] = self.external_filmography(request, obj, provider, library)
            context["imdb_search_url"] = "https://www.imdb.com/find/?" + urlencode({"q": obj.name, "s": "nm"})
        return super().render_change_form(request, context, add, change, form_url, obj)

    def external_filmography(self, request, person, provider, library=""):
        credits = FilmographyCredit.objects.filter(person_card__person=person)
        if provider:
            credits = credits.filter(work__provider=provider)
        credits = list(credits.select_related("work").order_by("work__title", "work_id", "job", "character", "pk"))
        local_media = local_filmography_media(credits)
        rows = []
        language = get_language()
        movie_admin = self.admin_site._registry[Movie]
        can_add_movie = movie_admin.has_add_permission(request) and movie_admin.has_view_permission(request)
        for credit in credits:
            work = credit.work
            media = local_media.get((work.provider, work.kind, work.external_id))
            can_view = media is not None and self.admin_site._registry[type(media)].has_view_or_change_permission(
                request, media,
            )
            if library and (media is not None and not can_view or (library == "linked") != can_view):
                continue
            local_url = reverse(
                f"admin:catalog_{media._meta.model_name}_change",
                args=[media.pk], current_app=self.admin_site.name,
            ) if can_view else ""
            title_url = local_url
            if media is None and can_add_movie and work.kind == FilmographyWork.Kind.MOVIE:
                search_url = reverse(f"admin:catalog_movie_{work.provider}_search", current_app=self.admin_site.name)
                title_url = f"{search_url}?{urlencode({'mode': 'id', 'external_id': work.external_id})}"
            rows.append({
                "work": work,
                "title": work.localized_title(language) or (str(media) if can_view else ""),
                "role": credit.job or credit.character,
                "department": credit.department,
                "url": local_url,
                "title_url": title_url,
            })
        return sorted(rows, key=lambda row: row["title"].casefold())

    def render_filmography(self, request, person):
        targets = {
            "movie": "movie",
            "show": "show",
            "season": "season",
            "episode": "episode",
        }
        references = [f"{owner}_card__{target}" for owner, target in targets.items()]
        queryset = CastCredit.objects.filter(person_card__person=person).select_related(
            "person_card", *references, "season_card__season__show", "episode_card__episode__season__show",
        ).prefetch_related(
            "season_card__season__show__provider_cards__translations",
            "episode_card__episode__season__show__provider_cards__translations",
        ).order_by("job", "character", "pk")
        crew, cast = [], []
        for credit in queryset:
            # У роли ровно одна привязка. Проверяем права на соответствующую карточку.
            # A credit has exactly one media link. Check permissions on that card.
            media = next(
                getattr(card, target)
                for owner, target in targets.items()
                if (card := getattr(credit, f"{owner}_card")) is not None
            )
            model_admin = self.admin_site._registry[type(media)]
            if not model_admin.has_view_or_change_permission(request, media):
                continue
            parents = ()
            if isinstance(media, Episode):
                parents = (media.season.show, media.season)
            elif isinstance(media, Season):
                parents = (media.show,)
            row = {
                "media": media,
                "parents": parents,
                "media_type": media._meta.verbose_name,
                "url": reverse(
                    f"admin:catalog_{media._meta.model_name}_change",
                    args=[media.pk], current_app=self.admin_site.name,
                ),
                "provider": credit.person_card.get_provider_display(),
                "role": credit.job or credit.character,
                "department": credit.department,
            }
            (crew if credit.job else cast).append(row)
        return render_to_string("admin/catalog/person/filmography.html", {"crew": crew, "cast": cast})
