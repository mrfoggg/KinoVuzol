from django.utils.translation import gettext_lazy as _


COLUMNS = {
    "title": (_("Название"), lambda row: row["title"].casefold()),
    "year": (_("Год"), lambda row: row["year"]),
    "release_date": (_("Дата релиза"), lambda row: row.get("release_date")),
    "providers": (_("Провайдеры"), lambda row: tuple(item["label"] for item in row["providers"]) or None),
    "tmdb": (_("Рейтинг TMDB из 10"), lambda row: row["tmdb_rating"]),
    "imdb": (_("Рейтинг IMDb из 10"), lambda row: row["imdb_rating"]),
    "rating": (_("Моя оценка"), lambda row: row["personal_rating"]),
    "status": (_("Статус просмотра"), lambda row: row["viewing"]["status"].casefold() if row["viewing"] else None),
    "last_watched": (_("Последний просмотр"), lambda row: (row["viewing"] or {}).get("last_watched")),
    "viewings": (_("Всего просмотров"), lambda row: (row["viewing"] or {}).get("completed")),
}


def sort_ordering(requested, columns, default):
    ordering = {}
    for token in requested.split(","):
        field = token.removeprefix("-")
        if field in columns:
            ordering.setdefault(field, token)
    return ordering or {default.removeprefix("-"): default}


def sort_columns(*, include_tmdb=True, is_seasons=False, include_added_at=False, include_plan_priority=False, include_release_date=False):
    columns = COLUMNS.copy()
    if not include_release_date:
        del columns["release_date"]
    if not include_tmdb:
        del columns["tmdb"]
    if is_seasons:
        columns["imdb"] = (_("Средний рейтинг эпизодов по IMDb"), columns["imdb"][1])
    if include_added_at:
        columns["added_at"] = (_("Дата добавления"), lambda row: row.get("added_at"))
    if include_plan_priority:
        columns["priority"] = (_("Приоритет плана"), lambda row: row["priority"])
    return columns


def table_sorting(rows, requested, *, default_sort=None, **column_options):
    columns = sort_columns(**column_options)
    default = default_sort or ("-added_at" if column_options.get("include_added_at") else "title")
    ordering = sort_ordering(requested, columns, default)
    tokens = list(ordering.values())
    priorities = {field: index for index, field in enumerate(ordering, start=1)}
    # Стабильная сортировка сохраняет результат менее приоритетных правил.
    # A stable sort preserves the ordering established by lower-priority rules.
    for field, token in reversed(ordering.items()):
        key = columns[field][1]
        present = [row for row in rows if key(row) is not None]
        rows = sorted(present, key=key, reverse=token.startswith("-")) + [
            row for row in rows if key(row) is None
        ]

    headers = []
    rules = []
    choices = []
    for field, (label, _sort_key) in columns.items():
        token = ordering.get(field)
        descending = token == f"-{field}"
        toggle = field if descending else f"-{field}"
        initial = f"-{field}" if field in {"priority", "release_date", "added_at"} else field
        other = [value for key, value in ordering.items() if key != field]
        headers.append({
            "label": label, "field": field, "priority": priorities.get(field), "descending": descending,
            "sort": ",".join([toggle if key == field else value for key, value in ordering.items()] if token else [initial, *other]),
        })
        if token is None:
            choices.append({"label": label, "sort": ",".join([*tokens, initial])})
    for index, (field, token) in enumerate(ordering.items()):
        flipped = field if token.startswith("-") else f"-{field}"
        up = tokens[:index - 1] + [token, tokens[index - 1]] + tokens[index + 1:] if index else []
        down = tokens[:index] + [tokens[index + 1], token] + tokens[index + 2:] if index + 1 < len(tokens) else []
        rules.append({
            "label": columns[field][0], "descending": token.startswith("-"),
            "flip": ",".join([*tokens[:index], flipped, *tokens[index + 1:]]),
            "up": ",".join(up), "down": ",".join(down),
            "remove": ",".join([*tokens[:index], *tokens[index + 1:]]),
        })
    return rows, headers, rules, choices
