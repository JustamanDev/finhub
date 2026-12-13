from django.contrib import admin
from django.utils import timezone

from assistant.models import AssistantKey


@admin.register(AssistantKey)
class AssistantKeyAdmin(admin.ModelAdmin):
    """Выпуск — только командой `assistant_key`: полный ключ в админке не показать."""

    list_display = ['name', 'user', 'prefix', 'expires_at', 'revoked_at', 'last_used_at']
    list_filter = ['revoked_at']
    search_fields = ['name', 'user__username', 'prefix']
    readonly_fields = [
        'user', 'name', 'prefix', 'expires_at', 'revoked_at', 'last_used_at',
        'created_at', 'updated_at',
    ]
    exclude = ['key_hash']
    actions = ['revoke_keys']

    def has_add_permission(self, request) -> bool:
        return False

    @admin.action(description='Отозвать выбранные ключи')
    def revoke_keys(self, request, queryset):
        queryset.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now(),
            updated_at=timezone.now(),
        )
