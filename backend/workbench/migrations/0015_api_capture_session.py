import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('workbench', '0014_apprecording_test_points'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ApiCaptureSession',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('status', models.CharField(choices=[('starting', 'starting'), ('recording', 'recording'), ('saved', 'saved'), ('cancelled', 'cancelled'), ('error', 'error')], default='starting', max_length=20)),
                ('allowed_hosts', models.JSONField(default=list)),
                ('resource_filter', models.CharField(default='api-only', max_length=20)),
                ('port', models.PositiveIntegerField(default=18080)),
                ('process_id', models.PositiveIntegerField(blank=True, null=True)),
                ('capture_count', models.PositiveIntegerField(default=0)),
                ('error', models.CharField(blank=True, max_length=300)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('entity', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='workbench.entity')),
                ('project', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='api_capture_sessions', to='workbench.project')),
            ],
            options={'ordering': ['-created_at']},
        ),
    ]
