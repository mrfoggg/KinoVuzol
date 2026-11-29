from .models import Company, CompanyCredit, CompanyProviderMetadata


Role = CompanyCredit.Role
COMPANY_ROLES = (Role.PRODUCTION, Role.STUDIO, Role.NETWORK, Role.DISTRIBUTOR, Role.SPECIAL_EFFECTS)


def tmdb_companies(payload, image_url):
    def logo(entry):
        return image_url(entry.get("logo_path"))

    return {
        role: _company_rows(payload[field], namespace, logo=logo)
        for field, namespace, role in (
            ("production_companies", "company", Role.PRODUCTION),
            ("networks", "network", Role.NETWORK),
        )
        if field in payload and payload[field] is not None
    }


def tvdb_companies(payload, artwork_url):
    def logo(entry):
        return artwork_url(entry.get("logo")) or artwork_url(entry.get("image"))

    companies = payload.get("companies")
    result = {}
    if isinstance(companies, dict):
        for role in COMPANY_ROLES:
            if companies.get(role) is not None:
                result[role] = _company_rows(companies[role], "company", logo=logo)
    elif isinstance(companies, list):
        result = {role: [] for role in (*COMPANY_ROLES, Role.UNKNOWN)}
        for row in companies:
            if not isinstance(row, dict):
                raise ValueError("Invalid company")
            source_type = (row.get("companyType") or {}).get("companyTypeName") or ""
            code = source_type.strip().lower().replace(" ", "_")
            role = {
                "production_company": Role.PRODUCTION,
                "special_effects_company": Role.SPECIAL_EFFECTS,
            }.get(code, code if code in COMPANY_ROLES else Role.UNKNOWN)
            result[role].extend(_company_rows([row], "company", source_type, logo=logo))
    elif companies is not None:
        raise ValueError("Invalid companies field")

    for field, role in (("originalNetwork", Role.ORIGINAL_NETWORK), ("latestNetwork", Role.LATEST_NETWORK)):
        if field in payload:
            network = payload[field]
            result[role] = _company_rows(
                [network] if network and network.get("id") else [], "company", logo=logo,
            )
    return result


def _company_rows(entries, namespace, source_type="", *, logo):
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError("Invalid company list")
    rows = []
    for entry in entries:
        if not isinstance(entry, dict) or type(entry.get("id")) is not int or entry["id"] <= 0:
            raise ValueError("Invalid company ID")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Invalid company name")
        rows.append((namespace, str(entry["id"]), name.strip()[:255], source_type[:255], logo(entry)))
    return rows


def save_company_credits(card, groups):
    # Вызывается внутри транзакции сохранения карточки медиа.
    # The caller runs this inside the transaction that saves the media card.
    credits = {}
    rows = [(*entry, role) for role, entries in groups.items() for entry in entries]
    for namespace, external_id, name, source_type, logo_url, role in sorted(rows):
        cards = CompanyProviderMetadata.objects.filter(
            provider=card.provider, namespace=namespace, external_id=external_id,
        )
        provider_card = cards.first()
        if provider_card is None:
            company = Company.objects.create(name=name)
            provider_card, created = cards.get_or_create(
                provider=card.provider, namespace=namespace, external_id=external_id,
                defaults={"company": company, "name": name, "logo_url": logo_url},
            )
            if not created:
                company.delete()
        # В другом фильме компания может прийти без логотипа. Сохраняем известную ссылку.
        # Another title may list the same company without a logo. Keep the known URL.
        if logo_url and logo_url != provider_card.logo_url:
            cards.update(logo_url=logo_url)
        credits[provider_card.pk, role] = source_type
    # Заменяем только категории, для которых провайдер прислал данные.
    # Replace only the categories included in the provider response.
    card.company_credits.filter(role__in=groups).delete()
    owner = card.company_credits.field.name
    CompanyCredit.objects.bulk_create([
        CompanyCredit(**{owner: card}, company_card_id=pk, role=role, source_type=source_type)
        for (pk, role), source_type in sorted(credits.items())
    ])
