from django import forms
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_variables
from unfold.widgets import UnfoldAdminPasswordWidget

from .models import SiteSettings
from .provider_credentials import ProviderCredentialsError, encrypt_credential


CREDENTIAL_FIELDS = {
    "tmdb_read_access_token": "TMDB_READ_ACCESS_TOKEN",
    "tvdb_api_key": "TVDB_API_KEY",
    "tvdb_pin": "TVDB_PIN",
    "omdb_api_key": "OMDB_API_KEY",
    "jellyfin_api_key": "JELLYFIN_API_KEY",
}
BANNER_EFFECT_FIELDS = {
    "banner_dimming_enabled": ("banner_dimming_start", "banner_dimming_strength"),
    "banner_blur_enabled": ("banner_blur_start", "banner_blur_radius"),
}


def credential_field(label, *, help_text=_("Оставьте поле пустым, чтобы сохранить прежнее значение.")):
    return forms.CharField(
        label=label,
        required=False,
        max_length=4096,
        widget=UnfoldAdminPasswordWidget(attrs={"autocomplete": "new-password"}),
        help_text=help_text,
    )


class SiteSettingsForm(forms.ModelForm):
    tmdb_read_access_token = credential_field(_("Токен доступа TMDB"))
    tvdb_api_key = credential_field(_("Ключ API TheTVDB"))
    tvdb_pin = credential_field(
        _("PIN TheTVDB"),
        help_text=_("Нужен только для ключа TheTVDB с подпиской пользователя. Если PIN не выдан, оставьте поле пустым. Пустое поле сохраняет прежнее значение."),
    )
    omdb_api_key = credential_field(_("API-ключ OMDb"))
    clear_omdb_api_key = forms.BooleanField(
        label=_("Удалить сохранённый API-ключ OMDb"), required=False
    )
    jellyfin_api_key = credential_field(_("API-ключ"))
    clear_jellyfin_api_key = forms.BooleanField(
        label=_("Удалить сохранённый API-ключ Jellyfin"), required=False
    )
    clear_tmdb_read_access_token = forms.BooleanField(
        label=_("Удалить сохранённый токен TMDB"), required=False
    )
    clear_tvdb_api_key = forms.BooleanField(
        label=_("Удалить сохранённый ключ TheTVDB"), required=False
    )
    clear_tvdb_pin = forms.BooleanField(
        label=_("Удалить сохранённый PIN TheTVDB"), required=False
    )

    class Meta:
        model = SiteSettings
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:
            for toggle, fields in BANNER_EFFECT_FIELDS.items():
                if not self[toggle].value():
                    for field in fields:
                        self.fields[field].required = False
        for field, name in CREDENTIAL_FIELDS.items():
            if self.instance.provider_credentials.get(name):
                self.fields[field].help_text = format_lazy(
                    "{} {}", _("Значение уже сохранено."), self.fields[field].help_text
                )

    @sensitive_variables()
    def clean(self):
        cleaned = super().clean()
        for toggle, fields in BANNER_EFFECT_FIELDS.items():
            if not cleaned.get(toggle):
                for field in fields:
                    if field in cleaned and cleaned[field] is None:
                        cleaned[field] = self.get_initial_for_field(self.fields[field], field)
        self.credential_updates = {}
        for field, name in CREDENTIAL_FIELDS.items():
            value = cleaned.pop(field, "")
            clear = cleaned.get(f"clear_{field}")
            if value and clear:
                self.add_error(field, _("Выберите замену или удаление значения."))
            elif clear:
                self.credential_updates[name] = None
            elif value:
                try:
                    self.credential_updates[name] = encrypt_credential(value)
                except ProviderCredentialsError as error:
                    self.add_error(field, str(error))
        return cleaned
