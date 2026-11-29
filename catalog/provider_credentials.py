from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from kinovuzol.local_credentials import KEY_PATH

from .models import SiteSettings


class ProviderCredentialsError(Exception):
    pass


@sensitive_variables()
def _cipher():
    try:
        key = settings.JELLYTRACK_CREDENTIALS_KEY or KEY_PATH.read_bytes().strip()
        return Fernet(key)
    except (OSError, ValueError) as error:
        raise ProviderCredentialsError(
            _("Ключ шифрования недоступен. Запустите KinoVuzol через run-local.fish или задайте JELLYTRACK_CREDENTIALS_KEY.")
        ) from error


@sensitive_variables()
def encrypt_credential(value):
    return _cipher().encrypt(value.encode("utf-8")).decode("ascii")


@sensitive_variables()
def get_provider_credentials(*names):
    saved = SiteSettings.get_solo().provider_credentials
    values = {}
    for name in names:
        values[name] = decrypt_saved_credential(saved, name) or getattr(settings, name)
    return values


@sensitive_variables()
def decrypt_saved_credential(saved, name):
    ciphertext = saved.get(name)
    if not ciphertext:
        return ""
    try:
        return _cipher().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as error:
        raise ProviderCredentialsError(
            _("Не удалось расшифровать сохранённые ключи провайдеров. Проверьте ключ шифрования.")
        ) from error
