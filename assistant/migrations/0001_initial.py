from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='AssistantKey',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='Создано')),
                ('updated_at', models.DateTimeField(auto_now=True, verbose_name='Обновлено')),
                ('name', models.CharField(max_length=64, verbose_name='Для кого')),
                ('prefix', models.CharField(max_length=16, unique=True, verbose_name='Префикс')),
                ('key_hash', models.CharField(max_length=64, verbose_name='SHA-256 ключа')),
                ('expires_at', models.DateTimeField(blank=True, null=True, verbose_name='Действует до')),
                ('revoked_at', models.DateTimeField(blank=True, null=True, verbose_name='Отозван')),
                ('last_used_at', models.DateTimeField(blank=True, null=True, verbose_name='Последнее обращение')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='assistant_keys', to=settings.AUTH_USER_MODEL, verbose_name='Владелец данных')),
            ],
            options={
                'verbose_name': 'Ключ ассистента',
                'verbose_name_plural': 'Ключи ассистента',
                'ordering': ['-created_at'],
            },
        ),
    ]
