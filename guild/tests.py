from datetime import datetime, timedelta

from django.test import TestCase
from django.utils import timezone

from guild.models import ApiKey, RaidEvent


class RaidApiTests(TestCase):
    def test_create_raid_creates_event_with_api_key_permission(self):
        api_key, raw_key = ApiKey.issue(
            name="Raid Creator",
            permissions=["raids:create", "raids:read"],
        )

        start_at = timezone.now() + timedelta(days=1)
        payload = {
            "title": "Moonlit Raid",
            "zone": "Temple of Veeshan",
            "start_at": start_at.isoformat(),
            "end_at": (start_at + timedelta(hours=2)).isoformat(),
            "description": "Test raid creation",
            "public": True,
        }

        response = self.client.post(
            "/api/v1/raids/create",
            data=payload,
            content_type="application/json",
            HTTP_X_API_KEY=raw_key,
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(RaidEvent.objects.count(), 1)
        self.assertEqual(RaidEvent.objects.get().title, "Moonlit Raid")


class RaidEventDisplayTests(TestCase):
    def test_string_uses_project_timezone_for_date(self):
        raid = RaidEvent(
            title="Rathe Council",
            start_at=datetime.fromisoformat("2026-11-19T00:04:00+00:00"),
            end_at=datetime.fromisoformat("2026-11-19T02:04:00+00:00"),
        )

        self.assertEqual(str(raid), "Rathe Council — 2026-11-18")


from django.contrib.auth import get_user_model
from django.urls import reverse

from guild.models import GuildMember, RaidAttendance
from guild.services.attendance import bulk_mark_attended, bulk_remove_attendance


def _raid(title, days_ago, hours=3):
    start = timezone.now() - timedelta(days=days_ago)
    return RaidEvent.objects.create(
        title=title,
        start_at=start,
        end_at=start + timedelta(hours=hours),
        status=RaidEvent.Status.COMPLETED,
    )


class BulkMarkAttendedTests(TestCase):
    def setUp(self):
        self.alice = GuildMember.objects.create(character_name="Alice", class_name="cleric")
        self.bob = GuildMember.objects.create(character_name="Bob", class_name="warrior")
        self.raid1 = _raid("Naggy", days_ago=3)
        self.raid2 = _raid("Vox", days_ago=1, hours=2)

    def test_creates_full_attendance_for_every_pair(self):
        result = bulk_mark_attended([self.alice, self.bob], [self.raid1, self.raid2])

        self.assertEqual(result, {"created": 4, "updated": 0, "skipped": 0})
        records = RaidAttendance.objects.all()
        self.assertEqual(records.count(), 4)
        for record in records:
            self.assertTrue(record.attended)
            self.assertEqual(record.attendance_percent, 100.0)
            self.assertEqual(record.arrival_time, record.raid_event.start_at)
            self.assertEqual(record.leave_time, record.raid_event.end_at)
        self.assertEqual(
            RaidAttendance.objects.get(member=self.alice, raid_event=self.raid1).total_raid_minutes,
            180,
        )

        self.alice.refresh_from_db()
        self.assertEqual(self.alice.last_raid_attended, self.raid2.start_at)

    def test_uses_recorded_raid_minutes_when_present(self):
        RaidAttendance.objects.create(
            raid_event=self.raid1, member=self.bob, attended=True,
            total_raid_minutes=150, attendance_percent=80.0,
        )

        bulk_mark_attended([self.alice], [self.raid1])

        record = RaidAttendance.objects.get(member=self.alice, raid_event=self.raid1)
        self.assertEqual(record.total_raid_minutes, 150)

    def test_existing_records_overwritten_or_skipped(self):
        RaidAttendance.objects.create(
            raid_event=self.raid1, member=self.alice, attended=False,
            attendance_percent=20.0,
        )

        result = bulk_mark_attended([self.alice], [self.raid1], overwrite_existing=False)
        self.assertEqual(result, {"created": 0, "updated": 0, "skipped": 1})
        self.assertFalse(RaidAttendance.objects.get().attended)

        result = bulk_mark_attended([self.alice], [self.raid1])
        self.assertEqual(result, {"created": 0, "updated": 1, "skipped": 0})
        record = RaidAttendance.objects.get()
        self.assertTrue(record.attended)
        self.assertEqual(record.attendance_percent, 100.0)


class BulkAttendanceAdminTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
        self.client.force_login(self.user)
        self.alice = GuildMember.objects.create(character_name="Alice", class_name="cleric")
        self.raid1 = _raid("Naggy", days_ago=3)
        self.raid2 = _raid("Vox", days_ago=1)
        self.url = reverse("admin:guild_guildmember_add_to_raids")

    def test_page_preselects_members_from_ids(self):
        response = self.client.get(f"{self.url}?ids={self.alice.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["members"], [str(self.alice.pk)])

    def test_action_redirects_to_page(self):
        response = self.client.post(
            reverse("admin:guild_guildmember_changelist"),
            {"action": "add_to_raids_action", "_selected_action": [self.alice.pk]},
        )
        self.assertRedirects(response, f"{self.url}?ids={self.alice.pk}&mode=add", fetch_redirect_response=False)

    def test_post_creates_attendance(self):
        response = self.client.post(self.url, {
            "members": [self.alice.pk],
            "mode": "add",
            "raids": [self.raid1.pk, self.raid2.pk],
            "overwrite_existing": "on",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            RaidAttendance.objects.filter(member=self.alice, attended=True, attendance_percent=100.0).count(),
            2,
        )

    def test_change_form_has_button(self):
        response = self.client.get(
            reverse("admin:guild_guildmember_change", args=[self.alice.pk])
        )
        self.assertContains(response, f"{self.url}?ids={self.alice.pk}")


class HistoryVisibilityTests(TestCase):
    def setUp(self):
        self.alice = GuildMember.objects.create(character_name="Alice", class_name="cleric")
        self.old_raid = _raid("Ancient Raid", days_ago=200)
        self.recent_raid = _raid("Recent Raid", days_ago=5)
        bulk_mark_attended([self.alice], [self.old_raid, self.recent_raid])

    def test_member_history_shows_old_raids_but_stats_stay_90_days(self):
        response = self.client.get(reverse("guild:member_summary", args=[self.alice.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ancient Raid")
        self.assertContains(response, "Recent Raid")
        self.assertEqual(response.context["attendance_count"], 1)
        self.assertEqual(response.context["lifetime_attendance_count"], 2)

    def test_attendance_page_newest_first_and_paginated(self):
        bob = GuildMember.objects.create(character_name="Bob", class_name="warrior")
        raids = [_raid(f"Filler {i}", days_ago=300 + i) for i in range(110)]
        bulk_mark_attended([bob], raids)

        response = self.client.get(reverse("guild:attendance"))
        page = response.context["records"]
        self.assertEqual(page.paginator.count, 112)
        self.assertEqual(page[0].raid_event, self.recent_raid)

        response = self.client.get(reverse("guild:attendance") + "?page=2")
        self.assertEqual(len(response.context["records"]), 12)


class BulkRemoveAttendanceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
        self.client.force_login(self.user)
        self.url = reverse("admin:guild_guildmember_add_to_raids")
        self.alice = GuildMember.objects.create(character_name="Alice", class_name="cleric")
        self.bob = GuildMember.objects.create(character_name="Bob", class_name="warrior")
        self.raid1 = _raid("Naggy", days_ago=3)
        self.raid2 = _raid("Vox", days_ago=1)
        bulk_mark_attended([self.alice, self.bob], [self.raid1, self.raid2])

    def test_service_removes_only_selected_pairs_and_updates_last_raid(self):
        deleted = bulk_remove_attendance([self.alice], [self.raid2])

        self.assertEqual(deleted, 1)
        self.assertEqual(RaidAttendance.objects.count(), 3)
        self.assertFalse(RaidAttendance.objects.filter(member=self.alice, raid_event=self.raid2).exists())
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.last_raid_attended, self.raid1.start_at)

    def test_admin_post_remove(self):
        response = self.client.post(self.url, {
            "mode": "remove",
            "members": [self.alice.pk, self.bob.pk],
            "raids": [self.raid1.pk],
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(RaidAttendance.objects.filter(raid_event=self.raid1).exists())
        self.assertEqual(RaidAttendance.objects.filter(raid_event=self.raid2).count(), 2)

    def test_remove_action_preselects_remove_mode(self):
        response = self.client.post(
            reverse("admin:guild_guildmember_changelist"),
            {"action": "remove_from_raids_action", "_selected_action": [self.alice.pk]},
        )
        self.assertRedirects(response, f"{self.url}?ids={self.alice.pk}&mode=remove", fetch_redirect_response=False)

        response = self.client.get(f"{self.url}?ids={self.alice.pk}&mode=remove")
        self.assertEqual(response.context["form"].initial["mode"], "remove")

    def test_page_provides_member_raid_map(self):
        response = self.client.get(f"{self.url}?ids={self.alice.pk}&mode=remove")
        member_raids = response.context["member_raids"]
        self.assertCountEqual(
            member_raids[str(self.alice.pk)],
            [str(self.raid1.pk), str(self.raid2.pk)],
        )
        self.assertContains(response, 'id="member-raids-data"')
