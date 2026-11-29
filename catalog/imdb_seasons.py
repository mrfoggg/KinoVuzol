from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from .models import Episode, IMDbRating


def season_imdb_averages(season_ids, provider_order):
    priority = {provider: index for index, provider in enumerate(provider_order)}
    episodes = Episode.objects.filter(season_id__in=season_ids).select_related(
        "item__imdb_card",
    ).prefetch_related("provider_cards")
    ids_by_season = defaultdict(list)
    for episode in episodes:
        direct = getattr(episode.item, "imdb_card", None)
        cards = sorted(episode.provider_cards.all(), key=lambda card: (
            priority.get(card.provider, len(priority)), card.provider,
        ))
        ids = [direct.imdb_id] if direct else []
        ids.extend(card.imdb_id for card in cards if card.imdb_id)
        if ids:
            ids_by_season[episode.season_id].append(ids)

    ratings = IMDbRating.objects.in_bulk({
        imdb_id for entries in ids_by_season.values() for ids in entries for imdb_id in ids
    })
    averages = {}
    for season_id, entries in ids_by_season.items():
        # Один эпизод даёт один голос в среднем, даже если у него несколько привязок.
        values = [
            next((ratings[imdb_id].average_rating for imdb_id in ids if imdb_id in ratings), None)
            for ids in entries
        ]
        values = [value for value in values if value is not None]
        if values:
            averages[season_id] = (sum(values) / len(values)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return averages
