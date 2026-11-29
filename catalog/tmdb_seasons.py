from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Avg

from .models import EpisodeProviderMetadata, MetadataProvider, SeasonProviderMetadata


def season_tmdb_ratings(season_ids):
    ratings = dict(SeasonProviderMetadata.objects.filter(
        season_id__in=season_ids, provider=MetadataProvider.TMDB, vote_average__gt=0,
    ).values_list("season_id", "vote_average"))

    # Вычисляем среднее при чтении, чтобы обновление эпизода сразу меняло оценку сезона.
    # Calculate the average on read so an episode update immediately changes the season rating.
    averages = EpisodeProviderMetadata.objects.filter(
        episode__season_id__in=season_ids, provider=MetadataProvider.TMDB, vote_average__gt=0,
    ).exclude(episode__season_id__in=ratings).order_by().values("episode__season_id").annotate(
        average=Avg("vote_average"),
    ).values_list("episode__season_id", "average")
    ratings.update({
        season_id: average.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        for season_id, average in averages
    })
    return ratings
