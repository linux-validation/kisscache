from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kiss_cache", "0019_resource_headers_hash")]

    operations = [
        migrations.AddField(
            model_name="resource",
            name="downloaded_bytes",
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]
