from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('workbench', '0016_apprecording_snapshots')]

    operations = [
        migrations.AddField(
            model_name='artifact',
            name='capture_session',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='artifacts',
                to='workbench.apicapturesession',
            ),
        ),
    ]
