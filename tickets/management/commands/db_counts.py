import hashlib
import json

from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = ("Print row counts (and a checksum of ids) for every TimeTrax table. Run it on the old "
            "and new database during a migration; the output should match line for line.")

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="Machine-readable output")

    def handle(self, *args, **opts):
        out = {}
        for model in apps.get_app_config("tickets").get_models():
            ids = list(model.objects.order_by("pk").values_list("pk", flat=True))
            out[model._meta.label] = {
                "rows": len(ids),
                "ids_sha1": hashlib.sha1(",".join(map(str, ids)).encode()).hexdigest()[:12],
            }
        if opts["json"]:
            self.stdout.write(json.dumps(out, indent=2, sort_keys=True))
            return
        for label in sorted(out):
            self.stdout.write(f"{label:28} {out[label]['rows']:>7}  {out[label]['ids_sha1']}")
