from collections import defaultdict
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import PermissionDenied

from django.core.paginator import Paginator
from django.db.models import F, Prefetch, Value
from django.db.models.functions import Coalesce, Lower, Trim
from django.shortcuts import redirect
from django.urls import reverse
from django.template.response import TemplateResponse
from django.utils.translation import gettext, gettext_lazy as _

from catalog.models import CastCredit, Company, CompanyCredit, CompanyProviderMetadata, MetadataProvider, Movie, Person, TVShow

from .image_urls import company_logo_image


DIRECTORIES = {
    "client_companies": _("Компании"),
    "client_people": _("Люди"),
    "client_roles": _("Роли"),
}

ROLE_FIELDS = {
    "character": _("Персонаж"),
    "job": _("Должность"),
}


def directory_merge_action(request, section):
    model, action = {
        "client_people": (Person, "merge_selected"),
        "client_companies": (Company, "merge_companies"),
    }.get(section, (None, None))
    if model is None or not admin.site.has_permission(request):
        return None
    return admin.site.get_model_admin(model).get_actions(request).get(action)


def merge_directory_rows(request, action):
    if action is None:
        raise PermissionDenied
    handler, _name, _description = action
    selected = request.POST.getlist(ACTION_CHECKBOX_NAME)
    try:
        if any(str(UUID(value)) != value for value in selected):
            raise ValueError
    except ValueError:
        messages.error(request, gettext("Список выбранных карточек изменился. Повторите выбор."))
        return redirect(request.get_full_path())

    # Используем проверки админки, а подтверждение рисуем в клиентском интерфейсе.
    people = request.resolver_match.url_name == "client_people"
    model_admin = admin.site.get_model_admin(Person if people else Company)
    response = handler(model_admin, request, model_admin.get_queryset(request))
    if isinstance(response, TemplateResponse):
        return TemplateResponse(request, "client/home.html", {
            "section": request.resolver_match.url_name,
            "section_title": action[2],
            "show_directory_merge": True,
            "merge_items": response.context_data["people" if people else "companies"],
            "merge_people": people,
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
        })
    if response is None:
        return redirect(request.get_full_path())
    if response.status_code == 302 and response.url != request.get_full_path():
        if people:
            return redirect(request.get_full_path())
        try:
            channel = UUID(request.POST.get("merge_channel", "")).hex
        except ValueError:
            return response
        return TemplateResponse(request, "client/directory_merge_success.html", {
            "merge_channel": channel,
            "card_url": response.url,
        })
    return response


CREDIT_MEDIA_IDS = (
    "movie_card__movie_id",
    Coalesce("show_card__show_id", "season_card__season__show_id", "episode_card__episode__season__show_id"),
)


def directory_portrait(cards):
    return next((card.photo_url for card in cards if card.photo_url), "")


def role_connections(credits, roles):
    names_by_field = defaultdict(set)
    for role in roles:
        names_by_field[role["kind"]].add(role["name"])

    person_ids_by_role = defaultdict(set)
    movie_ids_by_role = defaultdict(set)
    show_ids_by_role = defaultdict(set)
    for field, names in names_by_field.items():
        # Титры сезона и эпизода связываем с родительским сериалом.
        # Link season and episode credits to their parent show.
        entries = credits.filter(**{f"{field}__in": names}).order_by().values_list(
            field, "person_card__person_id", *CREDIT_MEDIA_IDS,
        ).distinct()
        for name, person_id, movie_id, show_id in entries:
            role = field, name
            person_ids_by_role[role].add(person_id)
            if movie_id:
                movie_ids_by_role[role].add(movie_id)
            if show_id:
                show_ids_by_role[role].add(show_id)

    person_ids = set().union(*person_ids_by_role.values())
    people = {
        person.pk: {
            "name": person.name,
            "photo": directory_portrait(sorted(person.provider_cards.all(), key=lambda card: card.provider)),
            "detail_url": reverse("client_person_detail", args=[person.pk]),
            "sort_name": person.name.strip().casefold(),
        }
        for person in Person.objects.filter(pk__in=person_ids).prefetch_related("provider_cards")
    }
    movies = role_media_rows(Movie, "client_movie_detail", movie_ids_by_role)
    shows = role_media_rows(TVShow, "client_series_detail", show_ids_by_role)
    return {
        role: {
            "people": sorted((people[person_id] for person_id in ids),
                             key=lambda person: (person["sort_name"], person["detail_url"])),
            "movies": movies.get(role, ()),
            "shows": shows.get(role, ()),
        }
        for role, ids in person_ids_by_role.items()
    }


def role_media_rows(model, route, ids_by_role):
    media_ids = set().union(*ids_by_role.values())
    media = {
        item.pk: {"title": str(item), "url": reverse(route, args=[item.pk])}
        for item in model.objects.filter(pk__in=media_ids)
        .select_related("item__imdb_card", "item__trakt_card")
        .prefetch_related("provider_cards__translations", "item__jellyfin_cards")
    }
    return {
        role: sorted((media[item_id] for item_id in ids if item_id in media),
                     key=lambda row: (row["title"].casefold(), row["url"]))
        for role, ids in ids_by_role.items()
    }


def people_directory_roles(credits, person_ids, kind):
    providers_by_role = defaultdict(set)
    movie_ids_by_role = defaultdict(set)
    show_ids_by_role = defaultdict(set)
    entries = credits.filter(person_card__person_id__in=person_ids).order_by().values_list(
        "person_card__person_id", "character", "job", "person_card__provider", *CREDIT_MEDIA_IDS,
    ).distinct()
    for person_id, character, job, provider, movie_id, show_id in entries:
        for field, name in (("character", character), ("job", job)):
            if not name or kind and field != kind:
                continue
            role = person_id, field, name
            providers_by_role[role].add(MetadataProvider(provider).label)
            if movie_id:
                movie_ids_by_role[role].add(movie_id)
            if show_id:
                show_ids_by_role[role].add(show_id)

    movies = role_media_rows(Movie, "client_movie_detail", movie_ids_by_role)
    shows = role_media_rows(TVShow, "client_series_detail", show_ids_by_role)
    roles_by_person = defaultdict(list)
    for role, providers in providers_by_role.items():
        person_id, field, name = role
        label = _("Персонаж: %(name)s") if field == "character" else _("Должность: %(name)s")
        roles_by_person[person_id].append({
            "label": str(label % {"name": name}),
            "providers": ", ".join(sorted(providers)),
            "works": (*movies.get(role, ()), *shows.get(role, ())),
        })
    return roles_by_person


def directory_context(request, section):
    query = request.GET.get("q", "").replace("\x00", "").strip()[:255]
    descending = request.GET.get("sort") == "-name"
    name_order = "-name" if descending else "name"
    is_roles = section == "client_roles"
    is_people = section == "client_people"
    is_company = section == "client_companies"
    kind = request.GET.get("kind")
    kind = kind if not is_company and kind in ROLE_FIELDS else None
    provider = request.GET.get("provider")
    provider = provider if provider in MetadataProvider.values else None
    credits = CastCredit.objects.all()
    if provider:
        credits = credits.filter(person_card__provider=provider)
    if is_roles:
        role_lists = []
        for field in (kind,) if kind else ROLE_FIELDS:
            role_credits = credits.exclude(**{field: ""}).order_by()
            if query:
                role_credits = role_credits.filter(**{f"{field}__icontains": query})
            role_lists.append(role_credits.values(name=F(field), kind=Value(field), name_key=Lower(Trim(field))).distinct())
        sources = role_lists[0].union(*role_lists[1:]) if len(role_lists) > 1 else role_lists[0]
        sources = sources.order_by("-name_key" if descending else "name_key", name_order, "kind")
    else:
        model = Company if is_company else Person
        provider_cards = Prefetch(
            "provider_cards", queryset=CompanyProviderMetadata.objects.defer("profile", "discovered_works"),
        ) if is_company else "provider_cards"
        sources = model.objects.order_by(name_order, "pk").prefetch_related(provider_cards)
        if is_people:
            name_key = Lower(Trim("name"))
            sources = sources.order_by(name_key.desc() if descending else name_key.asc(), "pk")
        if query:
            sources = sources.filter(name__icontains=query)
        if kind:
            # Подзапрос оставляет одну строку на человека, даже если у него несколько титров.
            people = credits.exclude(**{kind: ""}).order_by().values("person_card__person_id")
            sources = sources.filter(pk__in=people)
        elif provider:
            sources = sources.filter(provider_cards__provider=provider).distinct()

    page = Paginator(sources, 30).get_page(request.GET.get("page"))
    roles_by_person = {}
    if is_people:
        roles_by_person = people_directory_roles(credits, [person.pk for person in page], kind)

    roles_by_company = {}
    if is_company:
        credits = CompanyCredit.objects.filter(company_card__company_id__in=[company.pk for company in page])
        if provider:
            credits = credits.filter(company_card__provider=provider)
        entries = credits.order_by().values_list(
            "company_card__company_id", "role", "source_type", "company_card__provider",
        ).distinct()
        role_labels = dict(CompanyCredit.Role.choices)
        for company_id, role, source_type, credit_provider in entries:
            label = source_type if role == CompanyCredit.Role.UNKNOWN and source_type else role_labels.get(role, role)
            roles = roles_by_company.setdefault(company_id, {})
            roles.setdefault(str(label), set()).add(MetadataProvider(credit_provider).label)

    connections_by_role = role_connections(credits, page) if is_roles else {}
    rows = []
    for source in page:
        if is_roles:
            role_kind = source["kind"]
            rows.append({
                "name": source["name"],
                "detail": ROLE_FIELDS[role_kind],
                **connections_by_role.get((role_kind, source["name"]), {}),
                "query": urlencode({"filter": "roles", "person_role": f"{role_kind}:{source['name']}"}),
            })
        else:
            cards = sorted(source.provider_cards.all(), key=lambda card: card.provider)
            filter_tab, field = ("company", "company") if is_company else ("people", "person")
            roles = [
                {"label": label, "providers": ", ".join(sorted(providers))}
                for label, providers in roles_by_company.get(source.pk, {}).items()
            ]
            roles.extend(roles_by_person.get(source.pk, ()))
            rows.append({
                "id": source.pk,
                "detail_url": reverse("client_company_detail" if is_company else "client_person_detail", args=[source.pk]),
                "name": source.name,
                "roles": sorted(roles, key=lambda role: (role["label"].casefold(), role["label"])),
                "detail": ", ".join(sorted({card.get_provider_display() for card in cards})),
                "photo": directory_portrait(cards) if is_people else "",
                "logo": company_logo_image(cards) if is_company else None,
                "query": urlencode({"filter": filter_tab, field: source.pk}),
            })
    return {
        "directory_query": query,
        "directory_descending": descending,
        "directory_next_sort": "name" if descending else "-name",
        "directory_kind": kind,
        "directory_provider": provider,
        "directory_providers": MetadataProvider.choices,
        "directory_kinds": () if is_company else (
            ("character", _("Персонаж")), ("job", _("Съёмочная группа")),
        ),
        "directory_page": page,
        "directory_rows": rows,
        "directory_show_roles": is_company or is_people,
        "directory_detail_label": _("Тип роли") if is_roles else _("Провайдеры"),
    }
