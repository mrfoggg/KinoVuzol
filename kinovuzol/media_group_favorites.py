from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from catalog.models import MediaFranchiseFavorite, MovieCollectionFavorite


GROUP_FAVORITES = {
    "collection": (MovieCollectionFavorite, "collection", "client_movie_collections"),
    "franchise": (MediaFranchiseFavorite, "franchise", "client_franchises"),
}


@login_required(login_url="client_login")
@require_POST
def update_group_favorite(request, kind, group_id):
    if kind not in GROUP_FAVORITES or group_id > 2**63 - 1:
        raise Http404
    model, field, section = GROUP_FAVORITES[kind]
    favorites = model.objects.filter(user=request.user, **{f"{field}_id": group_id})
    operation = request.POST.get("operation")
    if operation == "add":
        group_model = model._meta.get_field(field).remote_field.model
        group = get_object_or_404(group_model, pk=group_id)
        favorites.get_or_create(user=request.user, **{field: group})
    elif operation == "remove":
        favorites.delete()
    else:
        return HttpResponseBadRequest()
    return redirect(reverse(section, fragment=f"collection-{group_id}"))
