from django.core.management.base import BaseCommand, CommandError

from tickets.backup import BackupError, run_backup


class Command(BaseCommand):
    help = ("Back up the database to every enabled backup location (Settings > Backups). "
            "Meant for a nightly systemd timer or cron job. Exits non-zero on any failure.")

    def handle(self, *args, **opts):
        try:
            runs = run_backup(trigger="scheduled")
        except BackupError as e:
            raise CommandError(str(e))
        failed = [r for r in runs if r.status != "ok"]
        for r in runs:
            line = f"{r.location_label}: {r.status} {r.filename} ({r.size_bytes} bytes)"
            self.stdout.write(line if r.status == "ok" else self.style.ERROR(f"{line} {r.error}"))
        if failed:
            raise CommandError(f"{len(failed)} location(s) failed")
