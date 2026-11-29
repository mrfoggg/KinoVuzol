from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.utils.translation import gettext_lazy as _


def validate_jellyfin_url(value):
    try:
        url = urlsplit(value)
    except ValueError as error:
        raise ValidationError(_("Укажите базовый адрес Jellyfin с HTTP или HTTPS.")) from error
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValidationError(_("Укажите базовый адрес Jellyfin с HTTP или HTTPS."))
    if url.username is not None or url.password is not None or "?" in value or "#" in value:
        raise ValidationError(_("Адрес Jellyfin должен быть без логина, пароля, параметров и фрагмента."))


def jellyfin_item_url(base_url, external_id):
    if not base_url or external_id is None:
        return ""
    try:
        validate_jellyfin_url(base_url)
    except ValidationError:
        return ""
    return f"{base_url.rstrip('/')}/web/#/details?id={external_id.hex}"


validate_jellyfin_key_env = RegexValidator(
    r"\AJELLYFIN_API_KEY(?:_[A-Z0-9]+(?:_[A-Z0-9]+)*)?\Z",
    _("Используйте JELLYFIN_API_KEY или имя с суффиксом, например JELLYFIN_API_KEY_HOME."),
)
