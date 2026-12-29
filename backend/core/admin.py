from datetime import timedelta
from uuid import UUID

from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import InterfaceError, OperationalError
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from rest_framework.exceptions import APIException

from . import staff
from .models import Assignment, Location, Profile, Quest, QuestStatus, Report, Run

admin.site.site_header = "Pingo operations"
admin.site.site_title = "Pingo"
# Account provisioning stays on the private management command path.
admin.site.unregister([User, Group])


class InspectionAdmin(admin.ModelAdmin):
    actions = None
    list_per_page = 30

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def lookup_allowed(self, lookup, value, request=None):
        # Hidden values must not become searchable through crafted changelist filters.
        hidden = {
            "parcel_ref", "evidence", "resolution_reason", "resolved_by", "user", "handover",
            "runner", "requester", "reporter",
        }
        if any(part.removesuffix("_id") in hidden for part in lookup.split("__")):
            return False
        return super().lookup_allowed(lookup, value, request)

    @method_decorator(sensitive_post_parameters("reason", "evidence"))
    def changelist_view(self, request, extra_context=None):
        if request.method == "POST":
            allowed = self.get_actions(request)
            actions = [action for action in request.POST.getlist("action") if action]
            selected = request.POST.getlist(ACTION_CHECKBOX_NAME)
            if (len(actions) != 1 or actions[0] not in allowed or len(selected) != 1
                    or request.POST.get("select_across") not in (None, "", "0")):
                raise PermissionDenied
            try:
                UUID(selected[0])
            except ValueError:
                raise PermissionDenied from None
        return super().changelist_view(request, extra_context)

    def confirm_one(self, request, queryset, *, action, title, form_class, apply):
        obj = queryset.filter(pk=request.POST[ACTION_CHECKBOX_NAME]).first()
        if obj is None:
            raise PermissionDenied
        form = form_class(request.POST if request.POST.get("confirm") == "yes" else None)
        if form.is_valid():
            try:
                apply(request.user, obj.pk, form)
            except ValidationError as exc:
                form.add_error(None, exc)
            except (APIException, InterfaceError, OperationalError):
                form.add_error(None, "Could not save the decision. Refresh and try again.")
            else:
                self.message_user(request, "Decision recorded.", messages.SUCCESS)
                return None
        if form.errors:
            # Do not echo a rejected credential or private evidence into the page.
            for errors in form.errors.values():
                for message in errors:
                    self.message_user(request, message, messages.ERROR)
            form = form_class()
        return TemplateResponse(request, "admin/core/decision.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "title": title,
            "target": obj, "action": action, "checkbox": ACTION_CHECKBOX_NAME, "form": form,
        })


@admin.register(Profile)
class ProfileAdmin(InspectionAdmin):
    actions = ["deactivate_student"]
    fields = list_display = ("alias", "id", "is_demo", "active", "created_at")
    search_fields = ("alias", "id")
    list_filter = ("is_demo",)
    list_select_related = ("user",)

    @admin.display(boolean=True)
    def active(self, obj):
        return obj.user.is_active

    def has_deactivate_permission(self, request):
        return staff.permitted(request.user, staff.DEACTIVATE)

    @admin.action(permissions=["deactivate"], description="Deactivate one student account")
    def deactivate_student(self, request, queryset):
        return self.confirm_one(
            request, queryset, action="deactivate_student", title="Deactivate student account",
            form_class=staff.ReasonForm, apply=staff.deactivate_student,
        )


@admin.register(Location)
class LocationAdmin(InspectionAdmin):
    fields = list_display = ("name", "enabled", "id", "created_at")
    search_fields = ("name",)
    list_filter = ("enabled",)


@admin.register(Run)
class RunAdmin(InspectionAdmin):
    list_display = ("id", "runner_alias", "location", "status", "capacity", "expires_at")
    fields = (*list_display, "created_at", "ended_at")
    list_filter = ("status", "location")
    list_select_related = ("runner__profile", "location")
    search_fields = ("id", "runner__profile__alias", "location__name")

    @admin.display(description="Runner")
    def runner_alias(self, obj):
        return obj.runner.profile.alias


@admin.register(Quest)
class QuestAdmin(InspectionAdmin):
    list_display = ("id", "requester_alias", "location", "status", "on_hold", "updated_at")
    fields = (*list_display, "size", "prepaid", "authorized", "run", "created_at",
              "expires_at", "hold_until")
    list_filter = ("status", "on_hold", "location")
    list_select_related = ("requester__profile", "location")
    search_fields = ("id", "requester__profile__alias", "location__name")

    @admin.display(description="Requester")
    def requester_alias(self, obj):
        return obj.requester.profile.alias


class OverdueFilter(admin.SimpleListFilter):
    title = "Custody"
    parameter_name = "overdue"

    def lookups(self, request, model_admin):
        return [("yes", "Collected for at least 30 minutes")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(
                quest__status=QuestStatus.COLLECTED, collected_at__lte=timezone.now() - timedelta(minutes=30),
                completed_at=None, released_at=None, returned_at=None,
            )
        return queryset


@admin.register(Assignment)
class AssignmentAdmin(InspectionAdmin):
    fields = list_display = ("id", "quest", "run", "accepted_at", "collected_at",
                             "completed_at", "released_at", "returned_at")
    list_filter = (OverdueFilter, "accepted_at", "completed_at", "released_at")
    list_select_related = ("quest", "run")
    search_fields = ("id", "quest__id", "run__id")


class ReportStateFilter(admin.SimpleListFilter):
    title = "Report state"
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return [("open", "Open"), ("resolved", "Resolved")]

    def queryset(self, request, queryset):
        if self.value() in ("open", "resolved"):
            return queryset.filter(resolved_at__isnull=self.value() == "open")
        return queryset


@admin.register(Report)
class ReportAdmin(InspectionAdmin):
    actions = ["resolve_report"]
    ordering = ("-resolved_at", "opened_at", "pk")
    list_display = ("id", "quest", "reporter_alias", "reason", "opened_status", "opened_at",
                    "resolution", "resolved_at")
    fields = (*list_display, "assignment", "verified_uncollected")
    list_select_related = ("quest", "reporter__profile")
    list_filter = (ReportStateFilter, "reason", "opened_status", "resolution")
    search_fields = ("id", "quest__id", "assignment__id")

    @admin.display(description="Reporter")
    def reporter_alias(self, obj):
        return obj.reporter.profile.alias

    def has_resolve_permission(self, request):
        return staff.permitted(request.user, staff.RESOLVE)

    @admin.action(permissions=["resolve"], description="Resolve one open report")
    def resolve_report(self, request, queryset):
        return self.confirm_one(
            request, queryset, action="resolve_report", title="Resolve pickup report",
            form_class=staff.ResolutionForm, apply=staff.resolve_report,
        )
