from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workbench', '0015_api_capture_session')]

    operations = [
        migrations.AddField(
            model_name='apprecording',
            name='snapshots',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
