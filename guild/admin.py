import hashlib
import secrets
from django.contrib import admin, messages
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django import forms


from .models import (
    ApiKey,
    GuildApplication,
    GuildMember,
    GuildNews,
    LootRecord,
    RaidEvent,
    Screenshot,
    RaidAttendance,
    RecurringRaidSchedule,
)

API_PERMISSION_CHOICES = [
    ("members:read", "Members — View"),
    ("members:update", "Members — Update"),

    ("raids:read", "Raids — View"),
    ("raids:create", "Raids — Create"),
    ("raids:update", "Raids — Update"),

    ("attendance:read", "Attendance — View"),
    ("attendance:update", "Attendance — Update"),

    ("loot:read", "Loot — View"),
    ("loot:update", "Loot — Update"),

    ("news:read", "Guild News — View"),
    ("news:update", "Guild News — Update"),

    ("applications:read", "Applications — View"),
    ("applications:update", "Applications — Update"),

    # Quarm reference database
    ("quarm:npcs:read", "Quarm NPCs — View"),
    ("quarm:npcs:bulk", "Quarm NPCs — Bulk download"),

    ("admin", "Administrator — All permissions"),
]

@admin.register(RecurringRaidSchedule)
class RecurringRaidScheduleAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "weekday_name",
        "start_time",
        "end_time",
        "zone",
        "status",
        "public",
        "enabled",
    )
    list_filter = ("weekday", "enabled", "public", "status")
    search_fields = ("title", "zone", "description")
    ordering = ("weekday", "start_time")
    actions = ("generate_next_week",)

    @admin.display(description="Weekday", ordering="weekday")
    def weekday_name(self, obj):
        return obj.get_weekday_display()

    @admin.action(description="Generate selected raids for next week")
    def generate_next_week(self, request, queryset):
        from .tasks import create_weekly_raids

        schedule_ids = list(queryset.values_list("id", flat=True))

        result = create_weekly_raids(schedule_ids=schedule_ids)

        self.message_user(
            request,
            (
                f"Created {result['created_count']} raid(s); "
                f"skipped {result['skipped_count']} existing raid(s)."
            ),
        )


@admin.register(RaidEvent)
class RaidEventAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "zone",
        "start_at",
        "end_at",
        "status",
        "public",
        "recurring_schedule",
    )
    list_filter = ("status", "public", "start_at", "recurring_schedule")
    search_fields = ("title", "zone", "description")
    ordering = ("-start_at",)
    date_hierarchy = "start_at"


class RaidChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        local_start = timezone.localtime(obj.start_at)
        label = f"{local_start:%Y-%m-%d %H:%M} — {obj.title}"
        if obj.zone:
            label += f" ({obj.zone})"
        if obj.status != RaidEvent.Status.COMPLETED:
            label += f" [{obj.get_status_display()}]"
        return label


class BulkRaidAttendanceForm(forms.Form):
    MODE_ADD = "add"
    MODE_REMOVE = "remove"

    mode = forms.ChoiceField(
        label="Action",
        choices=[
            (MODE_ADD, "Add attendance (attended, 100%)"),
            (MODE_REMOVE, "Remove attendance (delete records)"),
        ],
        initial=MODE_ADD,
        widget=forms.RadioSelect,
    )
    members = forms.ModelMultipleChoiceField(
        queryset=GuildMember.objects.all(),
        widget=FilteredSelectMultiple("members", is_stacked=False),
        help_text="Characters to add to, or remove from, the selected raids.",
    )
    raids = RaidChoiceField(
        queryset=RaidEvent.objects.order_by("-start_at"),
        widget=FilteredSelectMultiple("raids", is_stacked=False),
        help_text=(
            "Add: each selected member is recorded as attended at 100% "
            "(arrived at raid start, left at raid end) for every selected "
            "raid. Remove: each selected member's attendance record for "
            "every selected raid is deleted."
        ),
    )
    overwrite_existing = forms.BooleanField(
        required=False,
        initial=True,
        label="Overwrite existing attendance",
        help_text=(
            "Add only. If a member already has a record for a selected raid, "
            "set it to attended at 100%. Untick to leave existing records alone."
        ),
    )


@admin.register(GuildMember)
class GuildMemberAdmin(admin.ModelAdmin):
    list_display = ("character_name", "class_name", "level", "rank", "character_type", "active")
    list_filter = ("active", "rank", "class_name", "character_type", "raider")
    search_fields = ("character_name", "race", "bio")
    actions = ("add_to_raids_action", "remove_from_raids_action")

    def get_urls(self):
        custom = [
            path(
                "add-to-raids/",
                self.admin_site.admin_view(self.add_to_raids_view),
                name="guild_guildmember_add_to_raids",
            ),
        ]
        return custom + super().get_urls()

    def _raids_page_redirect(self, queryset, mode):
        ids = ",".join(str(pk) for pk in queryset.values_list("pk", flat=True))
        url = reverse("admin:guild_guildmember_add_to_raids")
        return HttpResponseRedirect(f"{url}?ids={ids}&mode={mode}")

    @admin.action(description="Add selected members to raids (attended, 100%%)")
    def add_to_raids_action(self, request, queryset):
        return self._raids_page_redirect(queryset, BulkRaidAttendanceForm.MODE_ADD)

    @admin.action(description="Remove selected members from raids")
    def remove_from_raids_action(self, request, queryset):
        return self._raids_page_redirect(queryset, BulkRaidAttendanceForm.MODE_REMOVE)

    def add_to_raids_view(self, request):
        user = request.user
        can_add = user.has_perm("guild.add_raidattendance")
        can_remove = user.has_perm("guild.delete_raidattendance")
        if not (can_add or can_remove):
            raise PermissionDenied

        from .services.attendance import (
            bulk_mark_attended,
            bulk_remove_attendance,
        )

        if request.method == "POST":
            form = BulkRaidAttendanceForm(request.POST)
            if form.is_valid():
                members = form.cleaned_data["members"]
                raids = form.cleaned_data["raids"]

                if form.cleaned_data["mode"] == BulkRaidAttendanceForm.MODE_REMOVE:
                    if not can_remove:
                        raise PermissionDenied
                    deleted = bulk_remove_attendance(members, raids)
                    self.message_user(
                        request,
                        (
                            f"Attendance removed: {deleted} record(s) deleted "
                            f"for {len(members)} member(s) across "
                            f"{len(raids)} raid(s)."
                        ),
                        messages.SUCCESS,
                    )
                else:
                    if not can_add:
                        raise PermissionDenied
                    result = bulk_mark_attended(
                        members,
                        raids,
                        overwrite_existing=form.cleaned_data["overwrite_existing"],
                        note=f"Added via admin bulk attendance by {user}",
                    )
                    self.message_user(
                        request,
                        (
                            f"Attendance saved: {result['created']} created, "
                            f"{result['updated']} updated, "
                            f"{result['skipped']} skipped (already recorded)."
                        ),
                        messages.SUCCESS,
                    )
                return HttpResponseRedirect(
                    reverse("admin:guild_guildmember_changelist")
                )
        else:
            ids = [
                pk for pk in request.GET.get("ids", "").split(",")
                if pk.strip().isdigit()
            ]
            mode = request.GET.get("mode")
            if mode not in (BulkRaidAttendanceForm.MODE_ADD, BulkRaidAttendanceForm.MODE_REMOVE):
                mode = BulkRaidAttendanceForm.MODE_ADD
            form = BulkRaidAttendanceForm(
                initial={"members": ids, "mode": mode, "overwrite_existing": True}
            )

        # member id -> ids of raids they have an attendance record for.
        # Used by the page to narrow the raid list in "Remove" mode.
        member_raids = {}
        for member_id, raid_id in RaidAttendance.objects.values_list(
            "member_id", "raid_event_id"
        ):
            member_raids.setdefault(str(member_id), []).append(str(raid_id))

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": "Add / remove members from raids",
            "form": form,
            "member_raids": member_raids,
            "media": self.media + form.media,
        }
        return render(
            request,
            "admin/guild/guildmember/add_to_raids.html",
            context,
        )


# @admin.register(RaidEvent)
# class RaidEventAdmin(admin.ModelAdmin):
#     list_display = ("title", "zone", "start_at", "end_at", "status", "public")
#     list_filter = ("status", "public", "start_at")
#     search_fields = ("title", "zone", "description")


@admin.register(LootRecord)
class LootRecordAdmin(admin.ModelAdmin):
    list_display = ("item_name", "member", "zone", "npc", "awarded_at")
    list_filter = ("zone", "awarded_at")
    search_fields = ("item_name", "member__character_name", "zone", "npc")
    autocomplete_fields = ("member",)
    list_display = (
        "item_name",
        "member",
        "raid_event",
        "awarded_at",
        "zone",
    )

    list_filter = (
        "raid_event",
        "zone",
        "awarded_at",
    )

    search_fields = (
        "item_name",
        "member__character_name",
        "raid_event__title",
        "npc",
    )

@admin.register(RaidAttendance)
class RaidAttendanceAdmin(admin.ModelAdmin):
    list_display = ("raid_event", "member", "attended")
    list_filter = ("attended",)
    search_fields = ("raid_event__title", "member__character_name")


@admin.register(GuildNews)
class GuildNewsAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "published_at",
        "is_published",
        "featured",
    )

    list_filter = (
        "is_published",
        "featured",
        "published_at",
    )

    search_fields = (
        "title",
        "summary",
        "body",
    )

    prepopulated_fields = {
        "slug": ("title",),
    }

    ordering = (
        "-published_at",
    )

@admin.register(Screenshot)
class ScreenshotAdmin(admin.ModelAdmin):
    list_display = ("title", "uploaded_at", "featured")
    list_filter = ("featured", "uploaded_at")


@admin.register(GuildApplication)
class GuildApplicationAdmin(admin.ModelAdmin):
    list_display = ("character_name", "class_name", "level", "discord_name", "status", "submitted_at")
    list_filter = ("status", "class_name", "submitted_at")
    search_fields = ("character_name", "discord_name", "why_join")



class ApiKeyAdminForm(forms.ModelForm):
    permissions = forms.MultipleChoiceField(
        label="Permissions",
        choices=API_PERMISSION_CHOICES,
        required=False,
        widget=FilteredSelectMultiple(
            verbose_name="permissions",
            is_stacked=False,
        ),
        help_text=(
            "Move permissions from Available permissions to "
            "Chosen permissions. Selecting Administrator grants "
            "access to every API operation."
        ),
    )

    class Meta:
        model = ApiKey
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance and self.instance.pk:
            existing_permissions = self.instance.permissions or []

            # Preserve any older/custom permissions that are not currently
            # listed in API_PERMISSION_CHOICES.
            known_values = {
                value
                for value, label in API_PERMISSION_CHOICES
            }

            custom_choices = [
                (permission, f"{permission} — Custom/legacy")
                for permission in existing_permissions
                if permission not in known_values
            ]

            if custom_choices:
                self.fields["permissions"].choices = (
                    API_PERMISSION_CHOICES + custom_choices
                )

            self.fields["permissions"].initial = existing_permissions

    def clean_permissions(self):
        permissions = list(
            self.cleaned_data.get("permissions", [])
        )

        # Administrator already grants everything, so other entries
        # are unnecessary when it is selected.
        if "admin" in permissions:
            return ["admin"]

        return permissions
@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    form = ApiKeyAdminForm

    list_display = (
        "name",
        "prefix",
        "active",
        "permission_summary",
        "created_at",
        "expires_at",
        "last_used_at",
        "is_expired",
    )

    list_filter = (
        "active",
        "created_at",
        "expires_at",
    )

    search_fields = (
        "name",
        "prefix",
    )

    readonly_fields = (
        "prefix",
        "key_hash",
        "created_at",
        "last_used_at",
    )

    fieldsets = (
        (
            "API key",
            {
                "fields": (
                    "name",
                    "active",
                    "permissions",
                ),
            },
        ),
        (
            "Expiration",
            {
                "fields": (
                    "expires_at",
                    "last_used_at",
                ),
            },
        ),
        (
            "Stored key information",
            {
                "fields": (
                    "prefix",
                    "key_hash",
                    "created_at",
                ),
                "classes": (
                    "collapse",
                ),
            },
        ),
    )

    @admin.display(
        boolean=True,
        description="Expired",
    )
    def is_expired(self, obj):
        return obj.expired

    @admin.display(description="Permissions")
    def permission_summary(self, obj):
        permissions = obj.permissions or []

        if "admin" in permissions:
            return "Administrator"

        if not permissions:
            return "None"

        return ", ".join(permissions)

    def save_model(self, request, obj, form, change):
        raw_key = None

        if not change and not obj.key_hash:
            raw_key = (
                f"lasf_{secrets.token_urlsafe(32)}"
            )

            obj.prefix = raw_key[:16]

            obj.key_hash = hashlib.sha256(
                raw_key.encode("utf-8")
            ).hexdigest()

        super().save_model(
            request,
            obj,
            form,
            change,
        )

        if raw_key:
            messages.warning(
                request,
                format_html(
                    "API key created. Copy it now because it "
                    "cannot be displayed again:<br><br>"
                    "<code style='font-size:1.1rem; "
                    "user-select:all;'>{}</code>",
                    raw_key,
                ),
            )
# class ApiKeyAdmin(admin.ModelAdmin):
#     list_display = ("name", "prefix", "active", "created_at", "expires_at", "last_used_at")
#     list_filter = ("active", "created_at", "expires_at")
#     search_fields = ("name", "prefix")
#     readonly_fields = ("prefix", "key_hash", "created_at", "last_used_at")

#     def has_add_permission(self, request):
#         # Issue keys with: python manage.py create_api_key "Client name" --permission loot:read
#         return False
