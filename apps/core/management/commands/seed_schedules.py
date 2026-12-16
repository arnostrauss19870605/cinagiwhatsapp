"""Create the recurring background jobs. Safe to run repeatedly.

    python manage.py seed_schedules
"""

from django.core.management.base import BaseCommand
from django_celery_beat.models import CrontabSchedule, IntervalSchedule, PeriodicTask


class Command(BaseCommand):
    help = "Create or update the platform's scheduled background jobs."

    def handle(self, *args, **options):
        every_minute, _ = IntervalSchedule.objects.get_or_create(
            every=1, period=IntervalSchedule.MINUTES
        )
        every_ten_minutes, _ = IntervalSchedule.objects.get_or_create(
            every=10, period=IntervalSchedule.MINUTES
        )
        nightly, _ = CrontabSchedule.objects.get_or_create(
            minute="15", hour="2", day_of_week="*", day_of_month="*", month_of_year="*"
        )

        PeriodicTask.objects.update_or_create(
            name="Give waiting chats to an available agent",
            defaults={
                "interval": every_minute,
                "task": "apps.channels_wa.tasks.sweep_unassigned",
                "queue": "default",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Tell the people on duty about chats waiting for a reply",
            defaults={
                "interval": every_minute,
                "task": "apps.channels_wa.tasks.alert_pending_chats",
                "queue": "default",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Move on workflows whose question went unanswered",
            defaults={
                "interval": every_minute,
                "task": "apps.workflows.tasks.expire_waiting_runs",
                "queue": "default",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Check WhatsApp for template approvals",
            defaults={
                "interval": every_ten_minutes,
                "task": "apps.channels_wa.tasks.poll_template_statuses",
                "queue": "default",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Refresh approved WhatsApp templates",
            defaults={
                "crontab": nightly,
                "task": "apps.channels_wa.tasks.sync_templates",
                "queue": "default",
            },
        )
        early_morning, _ = CrontabSchedule.objects.get_or_create(
            minute="45", hour="3", day_of_week="*", day_of_month="*", month_of_year="*"
        )
        monthly, _ = CrontabSchedule.objects.get_or_create(
            minute="30", hour="4", day_of_week="*", day_of_month="1", month_of_year="*"
        )
        PeriodicTask.objects.update_or_create(
            name="Bring call recordings home and empty Twilio",
            defaults={
                "interval": every_ten_minutes,
                "task": "apps.channels_voice.tasks.sweep_twilio",
                "queue": "voice",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Delete call recordings that have reached the end of their keeping period",
            defaults={
                "crontab": early_morning,
                "task": "apps.channels_voice.tasks.purge_expired_calls",
                "queue": "voice",
            },
        )
        PeriodicTask.objects.update_or_create(
            name="Check that stored call recordings are still intact",
            defaults={
                "crontab": monthly,
                "task": "apps.channels_voice.tasks.verify_recordings",
                "queue": "voice",
            },
        )
        self.stdout.write(self.style.SUCCESS("Scheduled jobs are set up."))
