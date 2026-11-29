from itertools import islice

from django.db import migrations


CARD_MODELS = ("MovieProviderMetadata", "SeasonProviderMetadata", "TVShowProviderMetadata")


def _convert_images(apps, schema_editor, *, reverse=False):
    for name in CARD_MODELS:
        cards = apps.get_model("catalog", name).objects.using(schema_editor.connection.alias)
        rows = cards.exclude(landscape_images=[]).only("provider", "landscape_images").iterator(chunk_size=1000)
        while batch := list(islice(rows, 1000)):
            for card in batch:
                if reverse:
                    card.landscape_images = [image["url"] for image in card.landscape_images]
                else:
                    image_type = "backdrop" if card.provider == "tmdb" else "background"
                    card.landscape_images = [{"url": url, "type": image_type} for url in card.landscape_images]
            cards.bulk_update(batch, ["landscape_images"])


def convert_images(apps, schema_editor):
    _convert_images(apps, schema_editor)


def restore_urls(apps, schema_editor):
    _convert_images(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("catalog", "0039_multiple_landscape_images")]

    operations = [
        migrations.RenameField(model_name=name.lower(), old_name="landscape_urls", new_name="landscape_images")
        for name in CARD_MODELS
    ] + [migrations.RunPython(convert_images, restore_urls)]
