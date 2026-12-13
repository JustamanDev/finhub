"""Ключ внешнего ассистента. Даёт только чтение и только данных своего владельца.

Сам ключ не хранится: в базе префикс для поиска и SHA-256 от полного ключа.
Полный ключ показывается один раз, при выпуске.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone

from core.models import TimestampedModel

KEY_SCHEME = 'fhk'
TOUCH_EVERY = timedelta(minutes=5)


def _digest(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()


class AssistantKey(TimestampedModel):
    """Read-only ключ для OwnerMe MCP. Не работает в обычном REST API."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='assistant_keys',
        verbose_name='Владелец данных',
    )
    name = models.CharField('Для кого', max_length=64)
    prefix = models.CharField('Префикс', max_length=16, unique=True)
    key_hash = models.CharField('SHA-256 ключа', max_length=64)
    expires_at = models.DateTimeField('Действует до', null=True, blank=True)
    revoked_at = models.DateTimeField('Отозван', null=True, blank=True)
    last_used_at = models.DateTimeField('Последнее обращение', null=True, blank=True)

    class Meta:
        verbose_name = 'Ключ ассистента'
        verbose_name_plural = 'Ключи ассистента'
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f'{self.name} ({KEY_SCHEME}_{self.prefix}_…)'

    @property
    def is_usable(self) -> bool:
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= timezone.now():
            return False
        return True

    @classmethod
    def issue(cls, user: User, name: str, days: int | None) -> tuple['AssistantKey', str]:
        """Новый ключ. Второй элемент — полный ключ, его больше нигде не будет."""
        prefix = secrets.token_hex(4)
        while cls.objects.filter(prefix=prefix).exists():
            prefix = secrets.token_hex(4)
        raw_key = f'{KEY_SCHEME}_{prefix}_{secrets.token_urlsafe(32)}'
        expires_at = timezone.now() + timedelta(days=days) if days else None
        key = cls.objects.create(
            user=user,
            name=name,
            prefix=prefix,
            key_hash=_digest(raw_key),
            expires_at=expires_at,
        )
        return key, raw_key

    @classmethod
    def find(cls, raw_key: str) -> 'AssistantKey | None':
        """Живой ключ по полному значению или None. Без подсказок, что не так."""
        parts = (raw_key or '').split('_', 2)
        if len(parts) != 3 or parts[0] != KEY_SCHEME or not parts[1] or not parts[2]:
            return None
        key = cls.objects.select_related('user').filter(prefix=parts[1]).first()
        if key is None:
            return None
        if not hmac.compare_digest(key.key_hash, _digest(raw_key)):
            return None
        if not key.is_usable:
            return None
        return key

    def revoke(self) -> None:
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=['revoked_at', 'updated_at'])

    def touch(self) -> None:
        """Отметка использования, не чаще раза в пять минут. Финансы не трогает."""
        now = timezone.now()
        if self.last_used_at is not None and now - self.last_used_at < TOUCH_EVERY:
            return
        AssistantKey.objects.filter(pk=self.pk).update(last_used_at=now)
        self.last_used_at = now
