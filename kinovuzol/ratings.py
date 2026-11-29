from django import forms
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from catalog.models import MediaItem, MediaKind, SiteSettings, UserRating, ViewingRatingPrompt
from catalog.rating_forms import display_rating, rating_limits, save_user_rating, user_rating_field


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


def rating_prompt_items(prompt):
    items = [prompt.item]
    if prompt.season_id:
        items.append(prompt.season.item)
    if prompt.show_id:
        items.append(prompt.show.item)
    return items


def pending_rating_prompt(user):
    prompt = ViewingRatingPrompt.objects.filter(user=user).select_related(
        "item__movie", "item__episode__season__show", "season__item", "show__item",
    ).order_by("pk").first()
    if prompt is None:
        return None

    scale = SiteSettings.get_solo().rating_scale
    maximum, places = rating_limits(scale)
    items = rating_prompt_items(prompt)
    ratings = dict(UserRating.objects.filter(user=user, item__in=items).values_list("item_id", "value"))
    labels = {
        MediaKind.MOVIE: _("Оценить фильм"),
        MediaKind.EPISODE: _("Оценить эпизод"),
        MediaKind.SEASON: _("Оценить сезон"),
        MediaKind.TV_SHOW: _("Оценить сериал"),
    }
    if prompt.item.kind == MediaKind.EPISODE:
        episode = prompt.item.episode
        title = f"{episode.season.show} · {episode.season} · {episode}"
    else:
        title = str(prompt.item.movie)
    return {
        "id": prompt.pk,
        "title": title,
        "ratings": [
            {
                "id": item.pk, "label": labels[item.kind],
                "value": display_rating(ratings.get(item.pk), scale),
                "maximum": maximum, "step": "0.1" if places else "1",
            }
            for item in items
        ],
    }


@login_required(login_url="client_login")
@require_POST
@transaction.atomic
def resolve_rating_prompt(request, prompt_id):
    prompt = ViewingRatingPrompt.objects.select_for_update().filter(pk=prompt_id, user=request.user).first()
    if prompt is None:
        return HttpResponse(status=204)
    if request.POST.get("operation") == "skip":
        prompt.delete()
        return HttpResponse(status=204)

    scale = SiteSettings.get_solo().rating_scale
    maximum, _places = rating_limits(scale)
    form = forms.Form(request.POST)
    for item in rating_prompt_items(prompt):
        field = f"rating-{item.pk}"
        if field in request.POST:
            form.fields[field] = user_rating_field(scale)
    if not form.is_valid():
        return JsonResponse({"error": next(iter(form.errors.values()))[0]}, status=400)
    for field, value in form.cleaned_data.items():
        save_user_rating(request.user, field.removeprefix("rating-"), value, maximum)
    prompt.delete()
    return HttpResponse(status=204)
