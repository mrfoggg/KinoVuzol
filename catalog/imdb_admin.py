import sqlite3
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST, require_http_methods
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from .imdb_catalog import IMDbEpisodeLinkError, create_imdb_card, existing_cards, search_imdb
from .imdb_ids import normalize_imdb_id
from .import_notifications import track_import
from .tasks import refresh_imdb_ratings


class IMDbIDSearchForm(forms.Form):
    imdb_id = forms.CharField(label=_("IMDb ID"), max_length=20)

    def __init__(self, *args, person=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.person = person
        self.fields["imdb_id"].widget.attrs["placeholder"] = "nm1234567" if person else "tt1234567"

    def clean_imdb_id(self):
        value = normalize_imdb_id(self.cleaned_data["imdb_id"], person=self.person)
        if not value:
            raise forms.ValidationError(_("Введите корректный IMDb ID."))
        return value


class IMDbTitleSearchForm(forms.Form):
    q = forms.CharField(label=_("Название"), max_length=200)
    year = forms.IntegerField(label=_("Год"), min_value=1000, max_value=9999, required=False)


class IMDbSearchAdminMixin:
    imdb_person_search = False

    def imdb_admin_url(self, suffix):
        opts = self.model._meta
        return reverse(f"admin:{opts.app_label}_{opts.model_name}_{suffix}", current_app=self.admin_site.name)

    def get_urls(self):
        opts = self.model._meta
        return [
            path(
                "imdb-search/", self.admin_site.admin_view(self.imdb_search),
                name=f"{opts.app_label}_{opts.model_name}_imdb_search",
            ),
            path(
                "imdb-search/create/", self.admin_site.admin_view(require_POST(self.imdb_create)),
                name=f"{opts.app_label}_{opts.model_name}_imdb_create",
            ),
        ] + ([] if self.imdb_person_search else [
            path(
                "imdb-ratings/refresh/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.imdb_refresh_ratings)),
                name=f"{opts.app_label}_{opts.model_name}_imdb_refresh_ratings",
            ),
        ]) + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        context = dict(extra_context or {})
        if self.has_view_permission(request):
            search_url = self.imdb_admin_url("imdb_search")
            items = [{"title": _("Поиск по ID"), "path": f"{search_url}?mode=id", "icon": "tag"}]
            if self.model._meta.model_name in {"movie", "tvshow"}:
                items.insert(0, {
                    "title": _("Поиск по названию и году"), "path": f"{search_url}?mode=title", "icon": "search",
                })
            if self.can_refresh_imdb_ratings(request):
                items.append({
                    "title": _("Обновить рейтинги IMDb"),
                    "path": self.imdb_admin_url("imdb_refresh_ratings"),
                    "icon": "sync",
                })
            context["imdb_search_actions"] = {
                "title": "IMDb",
                "method_name": "imdb",
                "items": items,
            }
        return super().changelist_view(request, context)

    def can_refresh_imdb_ratings(self, request):
        return not self.imdb_person_search and self.has_change_permission(request)

    def imdb_refresh_ratings(self, request):
        if not self.can_refresh_imdb_ratings(request):
            raise PermissionDenied
        list_url = self.imdb_admin_url("changelist")
        if request.method == "POST":
            try:
                result = refresh_imdb_ratings.delay()
            except (OperationalError, RedisError):
                self.message_user(
                    request, _("Очередь импорта недоступна. Проверьте подключение к Redis."), messages.ERROR,
                )
            else:
                track_import(request, result, "IMDb", _("Рейтинги IMDb"))
                self.message_user(
                    request, _("Импорт поставлен в очередь."), messages.SUCCESS, extra_tags="import-queued",
                )
            return redirect(list_url)
        return TemplateResponse(request, "admin/catalog/media/imdb_refresh_ratings.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Обновить рейтинги IMDb"),
            "list_url": list_url,
        })

    def imdb_search(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        by_title = self.model._meta.model_name in {"movie", "tvshow"} and request.GET.get("mode") != "id"
        mode = "title" if by_title else "id"
        field = "imdb_id" if mode == "id" else "q"
        data = request.GET if field in request.GET else None
        form = IMDbTitleSearchForm(data) if by_title else IMDbIDSearchForm(data, person=self.imdb_person_search)
        results = []
        error = ""
        next_url = previous_url = ""
        if form.is_valid():
            try:
                page = max(1, min(int(request.GET.get("page", "1")), 10000))
            except ValueError:
                page = 1
            criteria = form.cleaned_data if mode == "id" else {
                "query": form.cleaned_data["q"], "year": form.cleaned_data.get("year"),
            }
            try:
                entries = search_imdb(self.model._meta.model_name, offset=(page - 1) * 50, **criteria)
            except sqlite3.Error:
                error = _("Индекс IMDb недоступен. Запустите команду build_imdb_search.")
            else:
                ids = [row["id"] for row in entries[:50]]
                linked = existing_cards(self.model, ids)
                for row in entries[:50]:
                    entry = dict(row)
                    if pk := linked.get(entry["id"]):
                        entry["local_url"] = reverse(
                            f"admin:catalog_{self.model._meta.model_name}_change", args=[pk],
                        )
                    entry["can_create"] = self.has_add_permission(request) and (
                        self.model._meta.model_name != "episode" or (
                            entry["parent"] and entry["season"] is not None and entry["number"] is not None
                        )
                    )
                    results.append(entry)
                params = request.GET.copy()
                if len(entries) > 50:
                    params["page"] = page + 1
                    next_url = "?" + params.urlencode()
                if page > 1:
                    params["page"] = page - 1
                    previous_url = "?" + params.urlencode()

        return TemplateResponse(request, "admin/catalog/media/imdb_search.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Поиск в IMDb"),
            "search_label": _("Поиск в IMDb"),
            "mode": mode,
            "form": form,
            "list_url": self.imdb_admin_url("changelist"),
            "create_url": self.imdb_admin_url("imdb_create"),
            "results": results, "error": error,
            "next_url": next_url, "previous_url": previous_url,
            "is_person": self.imdb_person_search,
        })


    def imdb_create(self, request):
        if not self.has_view_permission(request) or not self.has_add_permission(request):
            raise PermissionDenied
        imdb_id = normalize_imdb_id(request.POST.get("imdb_id"), person=self.imdb_person_search)
        if not imdb_id:
            raise Http404
        lookup_url = self.imdb_admin_url("imdb_search") + "?" + urlencode({"mode": "id", "imdb_id": imdb_id})
        try:
            entries = search_imdb(self.model._meta.model_name, imdb_id=imdb_id, include_details=True)
        except sqlite3.Error:
            self.message_user(request, _("Индекс IMDb недоступен. Запустите команду build_imdb_search."), messages.ERROR)
            return redirect(lookup_url)
        if not entries:
            raise Http404
        entry = entries[0]
        if self.model._meta.model_name == "episode" and (
            not entry["parent"] or entry["season"] is None or entry["number"] is None
        ):
            raise Http404
        try:
            pk = create_imdb_card(
                self.model, entry, can_add_season=request.user.has_perm("catalog.add_season"),
            )
        except IMDbEpisodeLinkError:
            self.message_user(request, _("Сначала создайте карточку сериала по IMDb ID. Если эпизод уже есть в каталоге, сверьте его IMDb ID."), messages.ERROR)
            return redirect(lookup_url)
        return redirect(reverse(f"admin:catalog_{self.model._meta.model_name}_change", args=[pk]))
