from django import forms
from django.utils.translation import gettext_lazy as _

from catalog.models import CommentPreference, MediaComment


class MediaCommentForm(forms.Form):
    text = forms.CharField(
        label=_("Ваш комментарий"),
        max_length=MediaComment._meta.get_field("text").max_length,
        widget=forms.Textarea(attrs={
            "form": "media-comment-form", "rows": 4,
            "class": "w-full rounded-lg border border-edge bg-canvas p-2 text-ink",
        }),
    )
    visibility = forms.ChoiceField(
        label=_("Видимость комментария"),
        choices=(("private", _("Приватный комментарий")), ("public", _("Публичный комментарий"))),
        widget=forms.RadioSelect(attrs={"form": "media-comment-form"}),
        help_text=_("Приватный комментарий виден только вам. Публичный могут увидеть другие пользователи KinoVuzol."),
    )


def show_public_comments(user):
    return CommentPreference.objects.filter(user=user, show_public_comments=True).exists()


def public_comments(user, item_id):
    if not show_public_comments(user):
        return ()
    return MediaComment.objects.filter(item_id=item_id, is_public=True).exclude(user=user).select_related(
        "user",
    ).order_by("-updated_at", "-pk")
