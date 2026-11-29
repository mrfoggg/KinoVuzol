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


def display_rating(value, scale):
    if value is None:
        return None
    maximum, places = rating_limits(scale)
    return (value * maximum / 10).quantize(
        Decimal("0.1") if places else Decimal("1"), rounding=ROUND_HALF_UP
    )


class UserRatingForm(BaseDialogForm):
    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        scale = SiteSettings.get_solo().rating_scale
        self.maximum, places = rating_limits(scale)
        value = UserRating.objects.filter(user=request.user, item_id=object_id).values_list(
            "value", flat=True
        ).first()
        self.fields["rating"] = forms.DecimalField(
            label=_("Моя оценка"),
            help_text=_("Оставьте поле пустым, чтобы убрать оценку."),
            required=False,
            min_value=0,
            max_value=self.maximum,
            decimal_places=places,
            widget=UnfoldAdminDecimalFieldWidget(attrs={"step": "0.1" if places else "1"}),
            initial=display_rating(value, scale),
        )

    def save(self):
        ratings = UserRating.objects.filter(user=self.request.user, item_id=self.object_id)
        value = self.cleaned_data["rating"]
        if value is None:
            ratings.delete()
        else:
            UserRating.objects.update_or_create(
                user=self.request.user,
                item_id=self.object_id,
                defaults={"value": value * 10 / self.maximum},
            )
