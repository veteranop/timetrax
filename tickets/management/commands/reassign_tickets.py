"""Reassign tickets (Items) to the right client, in bulk, with a dry run.

    python manage.py reassign_tickets --to-client 4 --from-client 2 --match studiofire --apply
    python manage.py reassign_tickets --to-client 4 --ids 987,996,1002 --apply

Dry run is the default: it prints what WOULD move (ticket, title, hours) and writes
nothing. Every moved ticket is recorded as an AuditEvent (action=ticket_reassigned)
so a reassignment is traceable after the fact. Worknotes follow their ticket, so the
hours move with it — check `--dry-run` output before applying.
"""

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Sum

from tickets.models import AuditEvent, Client, Item, WorkNote


class Command(BaseCommand):
    help = "Move tickets to another client (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--to-client", type=int, required=True, help="Target client id")
        parser.add_argument("--from-client", type=int, help="Only tickets currently on this client")
        parser.add_argument("--match", help="Only tickets whose title contains this text (case-insensitive)")
        parser.add_argument("--ids", help="Comma-separated ticket ids (Item.id, not the M-number)")
        parser.add_argument("--apply", action="store_true", help="Actually write (default: dry run)")

    def handle(self, *args, **opts):
        target = Client.objects.filter(pk=opts["to_client"]).first()
        if not target:
            raise CommandError(f"No client with id {opts['to_client']}")

        qs = Item.objects.all()
        if opts["from_client"]:
            qs = qs.filter(client_id=opts["from_client"])
        if opts["match"]:
            qs = qs.filter(title__icontains=opts["match"])
        if opts["ids"]:
            try:
                ids = [int(x) for x in opts["ids"].split(",") if x.strip()]
            except ValueError:
                raise CommandError("--ids must be comma-separated integers")
            qs = qs.filter(pk__in=ids)

        items = list(qs.select_related("client").order_by("id"))
        if not items:
            self.stdout.write("No tickets matched.")
            return

        total_hours = Decimal("0")
        for i in items:
            h = WorkNote.objects.filter(item=i).aggregate(t=Sum("hours"))["t"] or Decimal("0")
            total_hours += h
            self.stdout.write(f"  {i.id:>5} {i.ticket_number or '':<10} {i.status:<6} "
                              f"{str(h):>6}h  {i.client.name} -> {target.name}   {i.title[:70]}")

        self.stdout.write("")
        self.stdout.write(f"{len(items)} ticket(s), {total_hours}h -> {target.name}")

        if not opts["apply"]:
            self.stdout.write(self.style.WARNING("DRY RUN — nothing written (add --apply)"))
            return

        with transaction.atomic():
            Item.objects.filter(pk__in=[i.pk for i in items]).update(client=target)
            AuditEvent.objects.bulk_create([
                AuditEvent(action="ticket_reassigned", client=target,
                           detail={"item_id": i.id, "ticket_number": i.ticket_number,
                                   "from_client": i.client_id, "to_client": target.id,
                                   "via": "manage.py reassign_tickets"})
                for i in items
            ])
        self.stdout.write(self.style.SUCCESS(f"Moved {len(items)} ticket(s) to {target.name}."))
