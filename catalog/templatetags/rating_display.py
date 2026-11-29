from decimal import Decimal

from django import template
from django.template.defaultfilters import floatformat
from django.utils.formats import localize

register = template.Library()


@register.filter
def public_rating(value):
    rounded = floatformat(value, "2u")
    if not rounded:
        return ""
    return localize(Decimal(rounded.rstrip("0").rstrip(".")))
