"""Вход по ключу ассистента: `Authorization: Bearer fhk_…`.

Ключ работает только на `/api/v1/assistant/`. Обычный DRF Token и сессия
здесь не принимаются, а ключ ассистента не принимается в остальном API.
"""

from __future__ import annotations

import logging

from django.conf import settings
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.throttling import SimpleRateThrottle

from assistant.models import AssistantKey

logger = logging.getLogger('assistant')

INVALID = 'Ключ не подходит или истёк.'


class AssistantKeyAuthentication(BaseAuthentication):
    keyword = b'bearer'

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword:
            return None
        if len(parts) != 2:
            raise exceptions.AuthenticationFailed(INVALID)
        try:
            raw_key = parts[1].decode('ascii')
        except UnicodeError:
            raise exceptions.AuthenticationFailed(INVALID) from None

        key = AssistantKey.find(raw_key)
        if key is None or not key.user.is_active:
            # Ни ключа, ни его кусков в лог не пишем.
            logger.warning('assistant: rejected key')
            raise exceptions.AuthenticationFailed(INVALID)
        key.touch()
        return key.user, key

    def authenticate_header(self, request) -> str:
        return 'Bearer realm="finhub-assistant"'


class ReadOnlyAssistantKey(BasePermission):
    """Только GET/HEAD/OPTIONS и только с ключом ассистента."""

    message = 'Нужен ключ ассистента. Доступ только на чтение.'

    def has_permission(self, request, view) -> bool:
        return (
            request.method in SAFE_METHODS
            and isinstance(request.auth, AssistantKey)
        )


class AssistantKeyThrottle(SimpleRateThrottle):
    """Лимит запросов на ключ. Кэш — Redis на prod, в dev кэш пустой и лимита нет."""

    scope = 'assistant'

    def get_rate(self) -> str:
        return getattr(settings, 'ASSISTANT_API_RATE', '60/min')

    def get_cache_key(self, request, view):
        if not isinstance(request.auth, AssistantKey):
            return None
        return self.cache_format % {'scope': self.scope, 'ident': request.auth.pk}
