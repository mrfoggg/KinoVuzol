from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy as _
from unfold.decorators import action

from .models import Episode, Season, TVShow
from .viewing import (
    CONTAINER_VIEWING_OPERATIONS, MANUAL_VIEWING_OPERATIONS, ViewingActionUnavailable, ViewingPlaybackActive,
    has_live_viewing_playback, reset_viewing_history, update_viewing, viewing_state,
)


class ViewingAdminMixin:
    def has_viewing_permission(self, request, object_id=None):
        media = self.get_object(request, object_id) if object_id else None
        return media is not None and self.has_view_or_change_permission(request, media)

    @action(description=_("Просмотры"), permissions=["viewing"], url_path="viewing", icon="visibility")
    def viewing(self, request, object_id):
        media = get_object_or_404(self.get_queryset(request), pk=object_id)
        can_update = self.has_change_permission(request, media)
        is_series = isinstance(media, TVShow)
        is_container = isinstance(media, (Season, TVShow))
        if request.method == "POST":
            if not can_update:
                raise PermissionDenied
            operation = request.POST.get("operation")
            allowed_operations = CONTAINER_VIEWING_OPERATIONS if is_container else MANUAL_VIEWING_OPERATIONS
            if operation != "reset_viewing" and operation not in allowed_operations:
                return HttpResponseBadRequest(gettext("Недопустимое действие просмотра."))
            try:
                if operation == "reset_viewing":
                    reset_viewing_history(request.user, media)
                else:
                    update_viewing(request.user, media, operation, watched_on=request.POST.get("watched_on"))
            except ViewingPlaybackActive:
                self.message_user(request, gettext("Остановите воспроизведение в Jellyfin, чтобы изменить статус."), messages.WARNING)
            except ViewingActionUnavailable as error:
                self.message_user(request, str(error), messages.WARNING)
            return redirect(request.path)

        children = media.seasons.order_by("number") if is_series else (
            media.episodes.order_by("number") if isinstance(media, Season) else ()
        )
        links = []
        for child in children:
            child_admin = self.admin_site._registry[type(child)]
            if child_admin.has_view_or_change_permission(request, child):
                links.append((child, reverse(f"admin:catalog_{child._meta.model_name}_viewing", args=[child.pk])))
        return TemplateResponse(request, "admin/catalog/media/viewing.html", {
            **self.admin_site.each_context(request),
            "title": gettext("Просмотры"),
            "opts": self.model._meta,
            "media": media,
            "change_url": reverse(f"admin:catalog_{media._meta.model_name}_change", args=[media.pk]),
            "state": viewing_state(request.user, media),
            "can_update": can_update and not has_live_viewing_playback(request.user, media),
            "is_series": is_series,
            "is_episode": isinstance(media, Episode),
            "is_container": is_container,
            "children": links,
        })
