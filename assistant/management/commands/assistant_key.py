"""Выпуск, список и отзыв ключей ассистента.

    python manage.py assistant_key issue --username tg_123 --name ownerme-mcp --days 90
    python manage.py assistant_key list
    python manage.py assistant_key revoke --prefix 1a2b3c4d

Полный ключ печатается один раз, в stdout, и больше нигде не хранится.
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from assistant.models import KEY_SCHEME, AssistantKey


class Command(BaseCommand):
    help = 'Ключи read-only API ассистента: issue, list, revoke.'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)

        issue = sub.add_parser('issue', help='Выпустить ключ')
        issue.add_argument('--username', required=True, help='Django-пользователь, например tg_123')
        issue.add_argument('--name', required=True, help='Для кого ключ, например ownerme-mcp')
        issue.add_argument(
            '--days',
            type=int,
            default=90,
            help='Срок жизни в днях. 0 — бессрочно (не рекомендуется).',
        )

        sub.add_parser('list', help='Ключи без секретов')

        revoke = sub.add_parser('revoke', help='Отозвать ключ')
        revoke.add_argument('--prefix', required=True)

    def handle(self, *args, **options):
        action = options['action']
        if action == 'issue':
            self._issue(options)
        elif action == 'list':
            self._list()
        elif action == 'revoke':
            self._revoke(options['prefix'])

    def _issue(self, options):
        days = options['days']
        if days < 0:
            raise CommandError('--days не может быть отрицательным.')
        user = User.objects.filter(username=options['username'], is_active=True).first()
        if user is None:
            raise CommandError('Активного пользователя с таким username нет.')
        key, raw_key = AssistantKey.issue(user, options['name'], days or None)
        self.stdout.write(raw_key)
        expires = key.expires_at.isoformat() if key.expires_at else 'бессрочно'
        self.stderr.write(
            f'Ключ {KEY_SCHEME}_{key.prefix}_… выпущен, действует до: {expires}. '
            'Сохраните его сейчас в секретах OwnerMe MCP: второй раз его не показать.',
        )

    def _list(self):
        for key in AssistantKey.objects.select_related('user').order_by('-created_at'):
            state = 'активен' if key.is_usable else 'не действует'
            self.stdout.write(
                f'{key.prefix}\t{key.name}\t{key.user.username}\t{state}\t'
                f'до {key.expires_at or "—"}\tпоследний вызов {key.last_used_at or "—"}',
            )

    def _revoke(self, prefix: str):
        key = AssistantKey.objects.filter(prefix=prefix).first()
        if key is None:
            raise CommandError('Ключа с таким префиксом нет.')
        key.revoke()
        self.stdout.write(f'Ключ {prefix} отозван.')
