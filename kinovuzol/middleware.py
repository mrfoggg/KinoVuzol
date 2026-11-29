from django.conf import settings
from django.middleware.locale import LocaleMiddleware
from django.middleware.csp import ContentSecurityPolicyMiddleware, get_nonce
from django.utils import translation
from django.utils.csp import CSP, build_policy
from django.utils.translation.trans_real import parse_accept_lang_header

from catalog.models import SiteSettings


class AdminContentSecurityPolicyMiddleware(ContentSecurityPolicyMiddleware):
    def process_response(self, request, response):
        match = request.resolver_match
        header = str(CSP.HEADER_ENFORCE)
        if match and match.namespace == "admin" and header not in response:
            # Unfold вычисляет выражения Alpine.js и вставляет стили темы в HTML.
            # Эти разрешения действуют только для страниц админки.
            # Unfold evaluates Alpine.js expressions and injects theme styles into the HTML.
            # These permissions apply only to admin pages.
            policy = {
                **settings.SECURE_CSP,
                "script-src": [*settings.SECURE_CSP["script-src"], CSP.UNSAFE_EVAL],
                "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
            }
            if request.GET.get("_popup") == "1" and match.url_name in {
                "catalog_season_change",
                "catalog_episode_change",
            }:
                # Unfold показывает связанную карточку в iframe внутри той же админки.
                # Unfold displays the related object in an iframe on the same admin site.
                policy["frame-ancestors"] = [CSP.SELF]
            response.headers[header] = build_policy(policy, get_nonce(request))
        return super().process_response(request, response)


class SiteLocaleMiddleware(LocaleMiddleware):
    def process_request(self, request):
        supported = dict(settings.LANGUAGES)
        language = request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME)
        if language not in supported:
            language = self.browser_language(request)
        if language is None:
            # Читаем настройку из базы только когда cookie и браузер не дали язык.
            # Read the database setting only when neither the cookie nor the browser specifies a language.
            language = SiteSettings.get_solo().default_interface_language

        translation.activate(language)
        request.LANGUAGE_CODE = translation.get_language()

    @staticmethod
    def browser_language(request):
        for language, quality in parse_accept_lang_header(
            request.headers.get("Accept-Language", "")
        ):
            if quality <= 0 or language == "*":
                continue
            try:
                return translation.get_supported_language_variant(language)
            except LookupError:
                continue
        return None
