from collections import defaultdict
from datetime import timedelta

from django.db.models import (
    F,
    FloatField,
    IntegerField,
    Max,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..models import RaidAttendance, RaidEvent

def get_attendance_summary(days=90, now=None):
    """
    Calculate guild attendance for the requested rolling period.

    Logic:
        - Include raids between cutoff and now.
        - Future raids are excluded.
        - Alt attendance is credited to main_character.
        - Main + alt attendance is combined PER RAID.
        - A main can only receive ONE raid-attended credit per raid.
        - Per-raid attendance is capped at 100%.
        - Per-raid minutes are capped at the raid's available minutes.
    """

    now = now or timezone.now()
    cutoff_date = now - timedelta(days=days)

    # ---------------------------------------------------------
    # Total scheduled raid events
    # ---------------------------------------------------------
    total_raid_events = RaidEvent.objects.filter(
        start_at__gte=cutoff_date,
        start_at__lte=now,
    ).count()

    # ---------------------------------------------------------
    # Maximum available minutes per raid
    # ---------------------------------------------------------
    raids = list(
        RaidAttendance.objects
        .filter(
            raid_event__start_at__gte=cutoff_date,
            raid_event__start_at__lte=now,
        )
        .values("raid_event_id")
        .annotate(
            max_raid_minutes=Max("total_raid_minutes")
        )
    )

    raid_max_minutes = {
        row["raid_event_id"]: int(
            row["max_raid_minutes"] or 0
        )
        for row in raids
    }

    total_raid_minutes_available = sum(
        raid_max_minutes.values()
    )

    # ---------------------------------------------------------
    # Main + alt attendance grouped PER RAID
    #
    # ALT:
    #     credit attendance to main_character_id
    #
    # MAIN:
    #     credit attendance to member_id
    #
    # IMPORTANT:
    # Because this is grouped by:
    #
    #     credited_member_id + raid_event_id
    #
    # a main and any number of alts will produce exactly
    # ONE rollup row for that raid.
    # ---------------------------------------------------------
    rollups = (
        RaidAttendance.objects
        .filter(
            raid_event__start_at__gte=cutoff_date,
            raid_event__start_at__lte=now,
            attended=True,
        )
        .annotate(
            credited_member_id=Coalesce(
                F("member__main_character_id"),
                F("member_id"),
                output_field=IntegerField(),
            )
        )
        .values(
            "credited_member_id",
            "raid_event_id",
        )
        .annotate(
            raid_percent=Coalesce(
                Sum("attendance_percent"),
                Value(0.0),
                output_field=FloatField(),
            ),
            raid_minutes=Coalesce(
                Sum("total_raid_minutes"),
                Value(0),
                output_field=IntegerField(),
            ),
        )
    )

    # ---------------------------------------------------------
    # Player totals
    # ---------------------------------------------------------
    players = defaultdict(
        lambda: {
            "raids_attended": 0,
            "total_attendance_percent": 0.0,
            "total_raid_minutes": 0,
        }
    )

    # ---------------------------------------------------------
    # Roll each raid into player totals
    # ---------------------------------------------------------
    for row in rollups:
        main_id = row["credited_member_id"]
        raid_id = row["raid_event_id"]

        raid_percent = float(
            row["raid_percent"] or 0
        )

        raid_minutes = int(
            row["raid_minutes"] or 0
        )

        # -----------------------------------------------------
        # ONE attendance instance per raid.
        #
        # This row already represents:
        #
        #     main + all alts
        #
        # for ONE raid_event_id.
        # -----------------------------------------------------
        players[main_id]["raids_attended"] += 1

        # Main + alts cannot exceed 100% for one raid.
        raid_percent = min(
            raid_percent,
            100.0,
        )

        # Main + alts cannot exceed raid duration.
        max_minutes = raid_max_minutes.get(
            raid_id,
            0,
        )

        if max_minutes > 0:
            raid_minutes = min(
                raid_minutes,
                max_minutes,
            )

        players[main_id][
            "total_attendance_percent"
        ] += raid_percent

        players[main_id][
            "total_raid_minutes"
        ] += raid_minutes

    # ---------------------------------------------------------
    # Calculate final player percentages
    # ---------------------------------------------------------
    for stats in players.values():

        # ---------------------------------------------
        # Event participation:
        #
        # "How many raids did they attend?"
        #
        # Example:
        #     4 raids attended / 5 total = 80%
        # ---------------------------------------------
        if total_raid_events > 0:
            stats["raid_participation_percentage"] = (
                stats["raids_attended"]
                * 100.0
                / total_raid_events
            )
        else:
            stats["raid_participation_percentage"] = 0.0

        # ---------------------------------------------
        # Average per-raid attendance percentage:
        #
        # Example:
        #     100 + 75 + 50 + 100 + 0
        #     -----------------------
        #                5
        # ---------------------------------------------
        if total_raid_events > 0:
            stats["attendance_percentage"] = (
                stats["total_attendance_percent"]
                / total_raid_events
            )
        else:
            stats["attendance_percentage"] = 0.0

        # ---------------------------------------------
        # Raw-minute attendance:
        #
        # actual minutes / available minutes
        # ---------------------------------------------
        if total_raid_minutes_available > 0:
            stats[
                "attendance_percentage_raw_minutes"
            ] = (
                stats["total_raid_minutes"]
                * 100.0
                / total_raid_minutes_available
            )
        else:
            stats[
                "attendance_percentage_raw_minutes"
            ] = 0.0

    return {
        "cutoff_date": cutoff_date,
        "through_date": now,
        "total_raid_events": total_raid_events,
        "total_raid_minutes_available":
            total_raid_minutes_available,
        "players": dict(players),
    }

def bulk_mark_attended(members, raid_events, overwrite_existing=True, note=""):
    """
    Mark every member in `members` as attended (100%) for every raid in
    `raid_events`.

    For each member/raid pair:
        - arrival_time  = raid start
        - leave_time    = raid end
        - total_raid_minutes = the longest total already recorded for the
          raid (so the raid's "available minutes" in the summary is not
          inflated), falling back to the scheduled raid duration.
        - attendance_percent = 100

    Existing records are updated when `overwrite_existing` is True,
    otherwise they are left untouched.

    Returns a dict with created / updated / skipped counts.
    """
    from django.db import transaction

    from ..models import GuildMember

    members = list(members)
    raid_events = list(raid_events)

    if not members or not raid_events:
        return {"created": 0, "updated": 0, "skipped": 0}

    raid_ids = [raid.pk for raid in raid_events]
    member_ids = [member.pk for member in members]

    recorded_max_minutes = {
        row["raid_event_id"]: row["max_minutes"]
        for row in (
            RaidAttendance.objects
            .filter(raid_event_id__in=raid_ids)
            .values("raid_event_id")
            .annotate(max_minutes=Max("total_raid_minutes"))
        )
    }

    existing = {
        (record.member_id, record.raid_event_id): record
        for record in RaidAttendance.objects.filter(
            raid_event_id__in=raid_ids,
            member_id__in=member_ids,
        )
    }

    to_create = []
    to_update = []
    skipped = 0

    for raid in raid_events:
        minutes = recorded_max_minutes.get(raid.pk)
        if not minutes:
            minutes = max(
                int((raid.end_at - raid.start_at).total_seconds() // 60),
                0,
            )

        for member in members:
            record = existing.get((member.pk, raid.pk))

            if record is None:
                to_create.append(
                    RaidAttendance(
                        raid_event=raid,
                        member=member,
                        attended=True,
                        arrival_time=raid.start_at,
                        leave_time=raid.end_at,
                        total_raid_minutes=minutes,
                        attendance_percent=100.0,
                        notes=note,
                    )
                )
            elif overwrite_existing:
                record.attended = True
                record.arrival_time = raid.start_at
                record.leave_time = raid.end_at
                record.total_raid_minutes = minutes
                record.attendance_percent = 100.0
                to_update.append(record)
            else:
                skipped += 1

    with transaction.atomic():
        RaidAttendance.objects.bulk_create(to_create)
        RaidAttendance.objects.bulk_update(
            to_update,
            [
                "attended",
                "arrival_time",
                "leave_time",
                "total_raid_minutes",
                "attendance_percent",
            ],
        )

        # bulk_* skips RaidAttendance.save(), so refresh the cached
        # last_raid_attended once per member here instead.
        for member in GuildMember.objects.filter(pk__in=member_ids):
            member.update_last_raid_attended()

    return {
        "created": len(to_create),
        "updated": len(to_update),
        "skipped": skipped,
    }


def bulk_remove_attendance(members, raid_events):
    """
    Delete the attendance records of every member in `members` for every
    raid in `raid_events`. Returns the number of records deleted.
    """
    from django.db import transaction

    from ..models import GuildMember

    member_ids = [member.pk for member in members]
    raid_ids = [raid.pk for raid in raid_events]

    if not member_ids or not raid_ids:
        return 0

    with transaction.atomic():
        deleted, _ = RaidAttendance.objects.filter(
            member_id__in=member_ids,
            raid_event_id__in=raid_ids,
        ).delete()

        # QuerySet.delete() skips RaidAttendance.delete(), so refresh the
        # cached last_raid_attended here.
        for member in GuildMember.objects.filter(pk__in=member_ids):
            member.update_last_raid_attended()

    return deleted
