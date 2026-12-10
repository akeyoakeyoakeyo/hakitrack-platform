from django.contrib import admin

from . import models as m


@admin.register(m.AuditLogEntry)
class AuditLogEntryAdmin(admin.ModelAdmin):
    list_display = ("seq_id", "created_at_utc", "action", "object_type", "object_id", "actor")
    list_filter = ("action", "object_type")
    ordering = ("seq_id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EvidenceInline(admin.TabularInline):
    model = m.EvidenceArtifact
    extra = 0
    readonly_fields = ("sha256_hash", "size_bytes")


@admin.register(m.Case)
class CaseAdmin(admin.ModelAdmin):
    list_display = ("tracking_code", "acc_reference", "state", "category", "amount_kes", "advocate", "is_synthetic")
    list_filter = ("state", "category", "is_synthetic")
    search_fields = ("tracking_code", "acc_reference", "advocate__full_name", "complainant__full_name")
    inlines = [EvidenceInline]


for model in (
    m.Complainant, m.Advocate, m.StaffProfile, m.EvidenceArtifact, m.OCRAndExtraction, m.PIITokenVault,
    m.LegalCorpusChunk, m.AITriageOutput, m.OfficerDecision, m.NoticeAndLetter, m.AdvocateResponse,
    m.CaseTransition, m.NotificationLog,
):
    admin.site.register(model)
