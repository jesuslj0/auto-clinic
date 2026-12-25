from django.contrib import admin

from agent.models import AgentMemory, AgentProfile, ChatMessage, ConversationSession, ConversationStart, WhatsAppTemplate, WorkflowError


@admin.register(AgentMemory)
class AgentMemoryAdmin(admin.ModelAdmin):
    list_display = ('session_id', 'clinic', 'created_at')
    list_filter = ('clinic',)
    search_fields = ('session_id',)


@admin.register(WorkflowError)
class WorkflowErrorAdmin(admin.ModelAdmin):
    list_display = ('workflow', 'clinic', 'node_name', 'phone', 'created_at')
    list_filter = ('clinic', 'workflow')
    search_fields = ('workflow', 'workflow_name', 'phone', 'error_message')


@admin.register(ConversationSession)
class ConversationSessionAdmin(admin.ModelAdmin):
    list_display = (
        'phone', 'clinic', 'patient', 'unread_count', 'agent_paused', 'last_message_at'
    )
    list_filter = ('clinic', 'agent_paused', 'is_test')
    search_fields = ('phone',)
    readonly_fields = ('last_message_at', 'last_message_preview', 'unread_count')


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'clinic', 'session', 'sender', 'message_type', 'status')
    list_filter = ('clinic', 'direction', 'sender', 'message_type', 'status')
    search_fields = ('body', 'wa_message_id', 'session__phone')
    readonly_fields = ('created_at',)
    date_hierarchy = 'created_at'


@admin.register(AgentProfile)
class AgentProfileAdmin(admin.ModelAdmin):
    list_display = ('clinic', 'agent_name', 'tone', 'address_form', 'updated_at')
    readonly_fields = ('updated_at', 'updated_by')


@admin.register(WhatsAppTemplate)
class WhatsAppTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'language', 'clinic', 'category', 'status', 'updated_at')
    list_filter = ('clinic', 'status', 'category')
    search_fields = ('name', 'body', 'meta_template_id')
    readonly_fields = ('created_at', 'updated_at', 'updated_by')


@admin.register(ConversationStart)
class ConversationStartAdmin(admin.ModelAdmin):
    """Solo lectura: es el contador del cupo y un justificante."""

    list_display = ('created_at', 'clinic', 'session', 'origin', 'sent_by')
    list_filter = ('clinic', 'origin')
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
