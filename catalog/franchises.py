from django.utils.translation import gettext as _

from . import tvdb
from .models import MediaFranchise, MetadataProvider, MovieProviderMetadata, TVShowProviderMetadata


def get_official_tvdb_list_ids():
    token = tvdb._login()
    list_ids = set()
    page = 0
    while True:
        rows, next_page = tvdb._request(f"lists?page={page}", token=token, data_type=list, with_links=True)
        for row in rows:
            if isinstance(row, dict) and row.get("isOfficial") is True:
                list_id = row.get("id")
                if type(list_id) is int and list_id > 0:
                    list_ids.add(list_id)
        # TheTVDB может вернуть пустую страницу со ссылкой на следующую.
        # TheTVDB can return an empty page with a link to the next one.
        if not rows or not next_page:
            return sorted(list_ids)
        page += 1


def franchise_local_items(members):
    local = {}
    for kind, model, item_field in (
        ("movie", MovieProviderMetadata, "movie_id"),
        ("show", TVShowProviderMetadata, "show_id"),
    ):
        ids = {str(member["id"]) for member in members if member["kind"] == kind}
        local.update({
            (kind, int(external_id)): item_id
            for external_id, item_id in model.objects.filter(
                provider=MetadataProvider.TVDB, external_id__in=ids,
            ).values_list("external_id", item_field)
        })
    return local


def refresh_tvdb_franchise(list_id):
    token = tvdb._login()
    data = tvdb._request(f"lists/{list_id}/extended", token=token)
    if (
        data.get("id") != list_id or data.get("isOfficial") is not True
        or not isinstance(data.get("name"), str) or not data["name"].strip()
        or not isinstance(data.get("entities"), list)
    ):
        raise tvdb.TVDBError(_("TheTVDB вернул некорректные данные франшизы."))

    members = []
    seen = set()
    ordered = sorted(
        enumerate(data["entities"]),
        key=lambda pair: pair[1]["order"] if isinstance(pair[1], dict)
        and type(pair[1].get("order")) is int else pair[0],
    )
    for _index, entry in ordered:
        if not isinstance(entry, dict):
            continue
        for kind, key in (("movie", "movieId"), ("show", "seriesId")):
            external_id = entry.get(key)
            identity = (kind, external_id) if type(external_id) is int and external_id > 0 else None
            if identity and identity not in seen:
                seen.add(identity)
                members.append({"kind": kind, "id": external_id})

    for member in members:
        endpoint = "movies" if member["kind"] == "movie" else "series"
        record = tvdb._request(f"{endpoint}/{member['id']}", token=token, missing_ok=True)
        if record is None:
            continue
        if record.get("id") != member["id"] or not isinstance(record.get("name"), str):
            raise tvdb.TVDBError(_("TheTVDB вернул некорректные данные франшизы."))
        year = record.get("year")
        member.update(
            title=record["name"], poster=tvdb.artwork_url(record.get("image")),
            date=str(year) if type(year) is int or isinstance(year, str) else "",
        )
    MediaFranchise.objects.update_or_create(pk=list_id, defaults={
        "name": data["name"], "poster": tvdb.artwork_url(data.get("image")),
        "members": [member for member in members if member.get("title")],
    })
