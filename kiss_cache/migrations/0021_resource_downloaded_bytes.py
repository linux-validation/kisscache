from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kiss_cache", "0020_fetchlog")]

    operations = [
        migrations.AddField(
            model_name="resource",
            name="downloaded_bytes",
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]
