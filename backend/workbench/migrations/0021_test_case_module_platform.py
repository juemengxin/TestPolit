from django.db import migrations


def split_snapshot_modules(apps, schema_editor):
    Entity = apps.get_model('workbench', 'Entity')
    database = schema_editor.connection.alias
    modules = Entity.objects.using(database).filter(kind='test_case_module', parent__isnull=True)
    for module in modules.iterator():
        config = dict(module.config or {})
        points = config.get('snapshot_points', [])
        if not isinstance(points, list):
            continue
        by_platform = {'app': [], 'web': []}
        for point in points:
            if isinstance(point, dict) and point.get('platform') in by_platform:
                by_platform[point['platform']].append(point)
        present = [platform for platform, items in by_platform.items() if items]
        if not present:
            continue
        if len(present) == 1:
            config['platform'] = present[0]
            module.config = config
            module.save(update_fields=['config'])
            continue

        # Keep App points on the original row and create a separate Web row.
        app_config = {**config, 'platform': 'app', 'snapshot_points': by_platform['app']}
        web_config = {**config, 'platform': 'web', 'snapshot_points': by_platform['web']}
        module.config = app_config
        module.save(update_fields=['config'])
        Entity.objects.using(database).create(
            project_id=module.project_id,
            kind=module.kind,
            name=module.name,
            content=module.content,
            config=web_config,
            parent_id=module.parent_id,
            position=module.position,
            version=module.version,
            created_by_id=module.created_by_id,
        )


class Migration(migrations.Migration):
    dependencies = [('workbench', '0020_test_case_module')]
    operations = [migrations.RunPython(split_snapshot_modules, migrations.RunPython.noop)]
