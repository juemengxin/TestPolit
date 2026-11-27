from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workbench', '0013_job_decision')]

    operations = [
        migrations.AddField(
            model_name='apprecording',
            name='test_points',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
