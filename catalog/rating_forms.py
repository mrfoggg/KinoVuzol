from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.utils.translation import gettext_lazy as _
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminDecimalFieldWidget

from .models import RatingScale, SiteSettings, UserRating


def rating_limits(scale):
    return (
        5 if scale == RatingScale.FIVE else 10,
        1 if scale == RatingScale.TEN_DECIMAL else 0,
    )


def display_rating(value, scale, *, decimal_places=None):
    if value is None:
        return None
    maximum, places = rating_limits(scale)
    if decimal_places is not None:
        places = decimal_places
    return (value * maximum / 10).quantize(
        Decimal("0.1") if places else Decimal("1"), rounding=ROUND_HALF_UP
    )


def user_rating_field(scale, *, widget=None):
    maximum, places = rating_limits(scale)
    return forms.DecimalField(
        label=_("Моя оценка"),
        help_text=_("Оставьте поле пустым, чтобы убрать оценку."),
        required=False,
        min_value=0,
        max_value=maximum,
        decimal_places=places,
        widget=widget,
    )


def save_user_rating(user, item_id, value, maximum):
    ratings = UserRating.objects.filter(user=user, item_id=item_id)
    if value is None:
        ratings.delete()
    else:
        UserRating.objects.update_or_create(
            user=user, item_id=item_id, defaults={"value": value * 10 / maximum},
        )


class UserRatingForm(BaseDialogForm):
    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        scale = SiteSettings.get_solo().rating_scale
        self.maximum, places = rating_limits(scale)
        value = UserRating.objects.filter(user=request.user, item_id=object_id).values_list(
            "value", flat=True
        ).first()
        field = user_rating_field(
            scale, widget=UnfoldAdminDecimalFieldWidget(attrs={"step": "0.1" if places else "1"}),
        )
        field.initial = display_rating(value, scale)
        self.fields["rating"] = field

    def save(self):
        save_user_rating(self.request.user, self.object_id, self.cleaned_data["rating"], self.maximum)
