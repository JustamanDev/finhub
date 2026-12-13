"""Read-only API для голосового ассистента через OwnerMe MCP.

Контракт: docs/agent/assistant-mcp.md. Только GET, только ключ ассистента,
только данные владельца ключа. Выключено, пока ASSISTANT_API_ENABLED=False.
"""

from __future__ import annotations

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from assistant import readmodel
from assistant.auth import (
    AssistantKeyAuthentication,
    AssistantKeyThrottle,
    ReadOnlyAssistantKey,
)


class HttpsRequired(exceptions.PermissionDenied):
    default_detail = 'Только по HTTPS.'
    default_code = 'https_required'


@extend_schema(exclude=True)
class AssistantView(APIView):
    authentication_classes = [AssistantKeyAuthentication]
    permission_classes = [ReadOnlyAssistantKey]
    throttle_classes = [AssistantKeyThrottle]
    http_method_names = ['get', 'head', 'options']

    def initial(self, request, *args, **kwargs):
        # До проверки ключа: выключенный API для всех выглядит одинаково.
        if not getattr(settings, 'ASSISTANT_API_ENABLED', False):
            raise exceptions.NotFound()
        if getattr(settings, 'ASSISTANT_API_REQUIRE_HTTPS', True) and not request.is_secure():
            raise HttpsRequired()
        super().initial(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def handle_exception(self, exc):
        if isinstance(exc, readmodel.InvalidQuery):
            return Response(
                {'error': {'code': exc.code, 'message': str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().handle_exception(exc)

    def _flag(self, name: str) -> bool:
        return (self.request.query_params.get(name) or '').lower() in {'1', 'true', 'yes'}

    def _int(self, name: str, default: int) -> int:
        raw = self.request.query_params.get(name)
        if raw in (None, ''):
            return default
        try:
            return int(raw)
        except ValueError:
            raise readmodel.InvalidQuery(f'bad_{name}', f'{name}: нужно целое число.') from None


class OverviewView(AssistantView):
    def get(self, request):
        return Response(readmodel.overview(request.user, request.auth))


class BalancesView(AssistantView):
    def get(self, request):
        return Response(readmodel.balances(request.user))


class CategoriesView(AssistantView):
    def get(self, request):
        return Response(
            readmodel.categories(
                request.user,
                include_archived=self._flag('include_archived'),
            ),
        )


class SummaryView(AssistantView):
    def get(self, request):
        start, end = readmodel.resolve_range(request.query_params, readmodel.today_local())
        return Response(readmodel.summary(request.user, start, end))


class MonthPlanView(AssistantView):
    def get(self, request):
        year, month = readmodel.parse_month(
            request.query_params.get('month'),
            readmodel.today_local(),
        )
        return Response(readmodel.month_plan(request.user, year, month))


class RecurringView(AssistantView):
    def get(self, request):
        return Response(readmodel.recurring(request.user, self._int('days', 31)))


class DebtsView(AssistantView):
    def get(self, request):
        return Response(readmodel.debts(request.user))
