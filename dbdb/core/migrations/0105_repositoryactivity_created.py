import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0104_repository_activity'),
    ]

    operations = [
        migrations.AddField(
            model_name='repositoryactivity',
            name='created',
            # Existing rows get the time of the migration
            field=models.DateTimeField(auto_now_add=True, default=django.utils.timezone.now),
            preserve_default=False,
        ),
    ]
