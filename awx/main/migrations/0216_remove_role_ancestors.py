from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0215_event_counter_unique_index'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='role',
            name='ancestors',
        ),
        migrations.DeleteModel(
            name='RoleAncestorEntry',
        ),
    ]
