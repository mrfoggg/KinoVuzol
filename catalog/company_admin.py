from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db import transaction
from django.db.models import Case, Exists, OuterRef, Prefetch, Value, When
from django.db.models.functions import Concat, Lower
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin, TabularInline

from .models import Company, CompanyCredit, CompanyProviderMetadata, MetadataProvider, Movie, TVShow


class CompanyProviderInline(TabularInline):
    model = CompanyProviderMetadata
    fields = readonly_fields = ("provider", "namespace", "external_id", "name", "logo")
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Логотип"))
    def logo(self, card):
        if not card.logo_url:
            return None
        return render_to_string("admin/catalog/media/image_preview.html", {
            "thumbnail_url": card.logo_url,
            "large_url": card.logo_url,
            "name": _("Логотип"),
            "size": 120,
            "open_label": _("Увеличить логотип"),
            "close_label": _("Закрыть логотип"),
        })


class CompanyRoleFilter(admin.SimpleListFilter):
    title = _("Роль")
    parameter_name = "role"

    def lookups(self, request, model_admin):
        return CompanyCredit.Role.choices

    def queryset(self, request, queryset):
        role = self.value()
        roles = CompanyCredit.Role
        if role == roles.NETWORK:
            return queryset.filter(provider_cards__credits__role__in=[
                roles.NETWORK, roles.ORIGINAL_NETWORK, roles.LATEST_NETWORK,
            ]).distinct()
        if role in roles.values:
            return queryset.filter(provider_cards__credits__role=role).distinct()
        return queryset


@admin.register(Company)
class CompanyAdmin(ModelAdmin):
    list_display = ("name", "roles", "providers", "media_types")
    search_fields = ("name", "provider_cards__name", "provider_cards__external_id")
    ordering = ("name", "pk")
    inlines = [CompanyProviderInline]
    list_filter = (CompanyRoleFilter,)
    actions = ("merge_companies",)
    change_form_template = "admin/catalog/company/change_form.html"

    def has_merge_permission(self, request):
        return (
            self.has_change_permission(request) and self.has_delete_permission(request)
            and request.user.has_perm("catalog.change_companyprovidermetadata")
        )

    @admin.action(description=_("Объединить выбранные компании"), permissions=["merge"])
    def merge_companies(self, request, queryset):
        selected = request.POST.getlist(ACTION_CHECKBOX_NAME)
        companies = list(queryset.filter(pk__in=selected).prefetch_related("provider_cards"))
        ids = {str(company.pk) for company in companies}
        if len(ids) < 2 or ids != set(selected):
            self.message_user(request, _("Выберите хотя бы две доступные компании."), messages.WARNING)
            return None
        if request.POST.get("confirm_merge") == "1":
            target = request.POST.get("merge_target")
            if target in ids:
                with transaction.atomic():
                    locked = list(Company.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
                    if len(locked) == len(ids):
                        # Переносим карточки целиком, сохраняя внешние ID и ссылки из истории.
                        # Move whole provider cards to preserve external IDs and references in history.
                        CompanyProviderMetadata.objects.filter(company_id__in=ids).exclude(
                            company_id=target,
                        ).update(company_id=target)
                        Company.objects.filter(pk__in=ids).exclude(pk=target).delete()
                        self.message_user(request, _("Компании объединены."), messages.SUCCESS)
                        return redirect(reverse("admin:catalog_company_change", args=[target]))
                self.message_user(request, _("Список выбранных карточек изменился. Повторите выбор."), messages.ERROR)
                return redirect(request.get_full_path())
            self.message_user(request, _("Выберите карточку, которую нужно оставить."), messages.ERROR)
        return TemplateResponse(request, "admin/catalog/company/merge.html", {
            **self.admin_site.each_context(request),
            "title": _("Объединить выбранные компании"),
            "opts": self.model._meta,
            "companies": companies,
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
        })

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if getattr(request.resolver_match, "url_name", None) == "catalog_company_changelist":
            cards = CompanyProviderMetadata.objects.filter(company_id=OuterRef("pk"))
            credits = CompanyCredit.objects.filter(company_card__company_id=OuterRef("pk"))
            return queryset.alias(
                sort_roles=self.sort_labels(
                    (credits.filter(role=role), role.label) for role in CompanyCredit.Role
                ),
                sort_providers=self.sort_labels(
                    (cards.filter(provider=provider), provider.label) for provider in MetadataProvider
                ),
                sort_media_types=self.sort_labels((
                    (credits.filter(movie_card__isnull=False), Movie._meta.verbose_name),
                    (credits.filter(show_card__isnull=False), TVShow._meta.verbose_name),
                )),
            ).prefetch_related(Prefetch(
                "provider_cards__credits",
                queryset=CompanyCredit.objects.only("company_card", "role", "movie_card", "show_card"),
            ))
        return queryset

    @staticmethod
    def sort_labels(options):
        # Собираем подписи в том же порядке, в котором они показаны в колонке.
        # Combine labels in the same order as they appear in the column.
        return Lower(Concat(*(
            Case(When(Exists(matches), then=Value(f"{label}, ")), default=Value(""))
            for matches, label in options
        )))

    @admin.display(description=_("Роль"), ordering="sort_roles")
    def roles(self, company):
        roles = {credit.role for card in company.provider_cards.all() for credit in card.credits.all()}
        return ", ".join(str(role.label) for role in CompanyCredit.Role if role in roles) or None

    @admin.display(description=_("Провайдер"), ordering="sort_providers")
    def providers(self, company):
        providers = {card.provider for card in company.provider_cards.all()}
        return ", ".join(str(provider.label) for provider in MetadataProvider if provider in providers) or None

    @admin.display(description=_("Тип связанного объекта"), ordering="sort_media_types")
    def media_types(self, company):
        types = {
            Movie if credit.movie_card_id is not None else TVShow
            for card in company.provider_cards.all()
            for credit in card.credits.all()
        }
        return ", ".join(str(model._meta.verbose_name) for model in (Movie, TVShow) if model in types) or None

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None:
            credits = CompanyCredit.objects.filter(company_card__company=obj).select_related(
                "company_card", "movie_card__movie", "show_card__show",
            ).prefetch_related(
                "movie_card__movie__provider_cards__translations",
                "show_card__show__provider_cards__translations",
            ).order_by("role", "pk")
            rows = []
            for credit in credits:
                media = credit.movie_card.movie if credit.movie_card_id else credit.show_card.show
                model_admin = self.admin_site._registry[type(media)]
                if model_admin.has_view_or_change_permission(request, media):
                    rows.append({
                        "media": media,
                        "media_type": media._meta.verbose_name,
                        "url": reverse(f"admin:catalog_{media._meta.model_name}_change", args=[media.pk]),
                        "role": credit.get_role_display(),
                        "department": credit.source_type if credit.role == CompanyCredit.Role.UNKNOWN else "",
                        "provider": credit.company_card.get_provider_display(),
                    })
            context["company_credits"] = rows
        return super().render_change_form(request, context, add, change, form_url, obj)
