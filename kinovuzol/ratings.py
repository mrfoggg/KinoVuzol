from django import forms
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from catalog.models import MediaItem, SiteSettings
from catalog.rating_forms import rating_limits, save_user_rating, user_rating_field


@login_required(login_url="client_login")
@require_POST
def update_rating(request, item_id):
    get_object_or_404(MediaItem, pk=item_id)
    if "rating" not in request.POST:
        return JsonResponse({"error": _("Не удалось сохранить оценку.")}, status=400)
    scale = SiteSettings.get_solo().rating_scale
    form = forms.Form(request.POST)
    form.fields["rating"] = user_rating_field(scale)
    if not form.is_valid():
        return JsonResponse({"error": form.errors["rating"][0]}, status=400)

    maximum, _places = rating_limits(scale)
    save_user_rating(request.user, item_id, form.cleaned_data["rating"], maximum)
    return HttpResponse(status=204)
