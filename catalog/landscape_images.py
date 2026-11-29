from kinovuzol.languages import LANGUAGES


def supports_image_language(language, *, provider_codes=None):
    if language in (None, ""):
        return True
    if not isinstance(language, str):
        return False
    code = language.lower().replace("_", "-").split("-", 1)[0]
    allowed = {"en", *(code for code, _ in LANGUAGES)}
    if code in allowed:
        return True
    return any(code == provider_codes.get(language) for language in allowed) if provider_codes else False


def keep_image_preferences(card, fields):
    fields = fields.copy()
    for image_field, exclusion_field in (
        ("landscape_images", "excluded_landscape_urls"),
        ("logo_images", "excluded_logo_urls"),
    ):
        if image_field in fields and (excluded := set(getattr(card, exclusion_field))):
            fields[image_field] = [image for image in fields[image_field] if image["url"] not in excluded]
    return fields
