from itertools import chain
from uuid import UUID

from django import forms
from django.core.validators import MaxValueValidator
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from catalog.models import CastCredit, CompanyCredit, Episode, MetadataProvider, Movie, Season, TVShow, TVShowProviderMetadata


class SeriesRatingFilter(forms.Form):
    tmdb_min = forms.DecimalField(label=_("От"), required=False, min_value=0, max_value=10, decimal_places=2)
    tmdb_max = forms.DecimalField(label=_("До"), required=False, min_value=0, max_value=10, decimal_places=2)
    imdb_min = forms.DecimalField(label=_("От"), required=False, min_value=0, max_value=10, decimal_places=1)
    imdb_max = forms.DecimalField(label=_("До"), required=False, min_value=0, max_value=10, decimal_places=1)
    personal_min = forms.DecimalField(label=_("От"), required=False, min_value=0, decimal_places=1)
    personal_max = forms.DecimalField(label=_("До"), required=False, min_value=0, decimal_places=1)

    def __init__(self, data, *, maximum, include_tmdb=True):
        super().__init__(data)
        if not include_tmdb:
            del self.fields["tmdb_min"], self.fields["tmdb_max"]
        for name, field in self.fields.items():
            field.widget.attrs.update({"step": "0.01" if name.startswith("tmdb") else "0.1"})
            if name.startswith("personal"):
                field.widget.attrs["max"] = maximum
                field.validators.append(MaxValueValidator(maximum))

    def clean(self):
        values = super().clean()
        for prefix in ("tmdb", "imdb", "personal"):
            lower, upper = values.get(f"{prefix}_min"), values.get(f"{prefix}_max")
            if lower is not None and upper is not None and lower > upper:
                self.add_error(f"{prefix}_max", _("Верхняя граница должна быть не меньше нижней."))
        return values

    def apply(self, rows):
        for prefix, key in (("tmdb", "tmdb_rating"), ("imdb", "imdb_rating"), ("personal", "personal_rating")):
            lower = self.cleaned_data.get(f"{prefix}_min")
            upper = self.cleaned_data.get(f"{prefix}_max")
            if lower is not None or upper is not None:
                rows = [
                    row for row in rows
                    if row[key] is not None
                    and (lower is None or row[key] >= lower)
                    and (upper is None or row[key] <= upper)
                ]
        return rows


class CompanyFilter:
    movie_relation = "movie_card__movie_id"
    show_relation = "show_card__show_id"

    def __init__(self, query, *, is_movie):
        self.is_movie = is_movie
        scope = Q()
        if is_movie is not False:
            scope |= Q(movie_card__isnull=False)
        if is_movie is not True:
            scope |= Q(show_card__isnull=False)
        self.credits = CompanyCredit.objects.filter(scope)
        self.selection = ""
        self.role = ""
        self.companies = {}
        if query.get("filter") == "company" or query.get("company"):
            self._load_choices()
            company = query.get("company", "")
            try:
                self.selection = str(UUID(company))
            except ValueError:
                return
            role = query.get("company_role", "")
            if any(value == role for value, _label in self.companies.get(self.selection, {}).get("roles", ())):
                self.role = role

    def _load_choices(self):
        roles_by_company = {}
        entries = self.credits.order_by("company_card__company__name", "company_card__company_id").values_list(
            "company_card__company_id", "company_card__company__name", "role",
        ).distinct()
        for company_id, name, role in entries:
            key = str(company_id)
            self.companies.setdefault(key, {"name": name})
            roles_by_company.setdefault(key, set()).add(role)
        for key, company in self.companies.items():
            company["roles"] = [
                (role, str(label)) for role, label in CompanyCredit.Role.choices if role in roles_by_company[key]
            ]

    def apply(self, queryset, *, media_field="pk"):
        if not self.selection:
            return queryset
        # Оба условия относятся к одной записи о компании, чтобы роль другой компании не дала совпадение.
        credits = self.credits.filter(company_card__company_id=self.selection)
        if self.role:
            credits = credits.filter(role=self.role)
        is_movie = queryset.model is Movie if self.is_movie is None else self.is_movie
        relation = self.movie_relation if is_movie else self.show_relation
        return queryset.filter(**{f"{media_field}__in": credits.filter(**{f"{relation}__isnull": False}).values(relation)})


class PersonFilter:
    # Титры эпизода учитываются и в выдаче его сезона и сериала.
    # Титры всего сериала сами по себе не подтверждают участие в конкретном эпизоде.
    relations = {
        "client_movies": ("movie_card__movie_id",),
        "client_series": ("show_card__show_id", "season_card__season__show_id", "episode_card__episode__season__show_id"),
        "client_seasons": ("season_card__season_id", "episode_card__episode__season_id"),
        "client_episodes": ("episode_card__episode_id",),
    }

    sections_by_model = {Movie: "client_movies", TVShow: "client_series", Season: "client_seasons", Episode: "client_episodes"}

    def __init__(self, query, *, section, extra_credits=()):
        self.section = section
        media_relations = self.relations[section] if section else tuple(chain.from_iterable(self.relations.values()))
        self.extra_item_ids = set()
        self.selection = ""
        raw_value = query.get("person")
        if raw_value:
            try:
                self.selection = str(UUID(raw_value))
            except ValueError:
                pass

        self.role = ""
        self.role_field, _separator, self.role_name = query.get("person_role", "").partition(":")
        if (
            self.role_field in {"character", "job"}
            and 0 < len(self.role_name) <= 500 and "\x00" not in self.role_name
        ):
            self.role = f"{self.role_field}:{self.role_name}"

        self.choices = {}
        self.role_choices = {}
        tab = query.get("filter")
        if tab in {"people", "roles"}:
            scope = Q()
            for relation in media_relations:
                scope |= Q(**{f"{relation}__isnull": False})
            entries = CastCredit.objects.filter(scope).order_by(
                "person_card__person__name", "person_card__person_id",
            ).values_list("person_card__person_id", "person_card__person__name", "character", "job").distinct()
            roles = {}
            for person_id, name, character, job in chain(entries, extra_credits):
                key = str(person_id)
                self.choices.setdefault(key, {"name": name})
                options = roles.setdefault(key, set())
                if character:
                    options.add((f"character:{character}", str(_("Персонаж: %(name)s") % {"name": character})))
                if job:
                    options.add((f"job:{job}", str(_("Должность: %(name)s") % {"name": job})))
            for key, person in self.choices.items():
                person_roles = roles[key]
                if tab == "roles":
                    for code, label in person_roles:
                        role = self.role_choices.setdefault(code, {"name": label, "roles": []})
                        role["roles"].append((key, person["name"]))
                else:
                    person["roles"] = sorted(person_roles, key=lambda entry: (entry[1].casefold(), entry[0]))
            self.role_choices = dict(sorted(
                self.role_choices.items(), key=lambda entry: (entry[1]["name"].casefold(), entry[0]),
            ))

    @property
    def selected_roles(self):
        if not self.selection and self.role:
            label = _("Персонаж: %(name)s") if self.role_field == "character" else _("Должность: %(name)s")
            return [(self.role, str(label % {"name": self.role_name}))]
        return self.choices.get(self.selection, {}).get("roles", ())

    @property
    def selected_people(self):
        if not self.role and self.selection in self.choices:
            return [(self.selection, self.choices[self.selection]["name"])]
        return self.role_choices.get(self.role, {}).get("roles", ())

    def apply(self, queryset):
        if not self.selection and not self.role:
            return queryset
        credits = CastCredit.objects.order_by()
        if self.selection:
            credits = credits.filter(person_card__person_id=self.selection)
        if self.role:
            credits = credits.filter(**{self.role_field: self.role_name})
        matches = Q()
        section = self.section or self.sections_by_model[queryset.model]
        for relation in self.relations[section]:
            matches |= Q(pk__in=credits.filter(**{f"{relation}__isnull": False}).values(relation))
        return queryset.filter(matches | Q(pk__in=self.extra_item_ids))


class TitleYearFilter(forms.Form):
    title = forms.CharField(label=_("Название"), required=False, max_length=255)
    year = forms.IntegerField(
        label=_("Год"), required=False, min_value=1, max_value=9999,
        widget=forms.NumberInput(attrs={"step": 1}),
    )

    def apply(self, rows):
        title = self.cleaned_data["title"].casefold()
        year = self.cleaned_data["year"]
        return [
            row for row in rows
            if (year is None or row["year"] == year)
            and (not title or title in row["title"].casefold() or any(
                title in alias.casefold() for alias in row["title_aliases"]
            ))
        ]


class ProductionStatusFilter:
    def __init__(self, query):
        provider = query.get("production_provider")
        status = query.get("production_status")
        self.provider = provider if provider in MetadataProvider.values else ""
        self.status = status if self.provider and status in TVShowProviderMetadata.Status.values else ""
        self.providers = {}
        if query.get("filter") == "production":
            statuses = set(TVShowProviderMetadata.objects.order_by().values_list("provider", "status").distinct())
            self.providers = {
                provider: {
                    "name": label,
                    "roles": [
                        (code, str(status_label))
                        for code, status_label in TVShowProviderMetadata.Status.choices
                        if (provider, code) in statuses
                    ],
                }
                for provider, label in MetadataProvider.choices
            }

    @property
    def selected_statuses(self):
        return self.providers.get(self.provider, {}).get("roles", ())

    def apply(self, rows):
        if not self.provider:
            return rows
        # Сверяем статус с карточкой выбранного провайдера, независимо от его приоритета.
        return [
            row for row in rows
            if self.provider in row["production_statuses"]
            and (not self.status or row["production_statuses"][self.provider] == self.status)
        ]
