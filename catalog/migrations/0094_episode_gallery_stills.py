from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0093_media_franchises"),
    ]

    operations = [
        migrations.AddField(
            model_name="episodeprovidermetadata",
            name="gallery_still_paths",
            field=models.JSONField(editable=False, null=True),
        ),
    ]
