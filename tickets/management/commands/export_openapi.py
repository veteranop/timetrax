import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from tickets.openapi import spec


class Command(BaseCommand):
    help = "Write the /api/v1 OpenAPI document to docs/openapi.json"

    def handle(self, *args, **opts):
        path = Path(settings.BASE_DIR) / "docs" / "openapi.json"
        path.write_text(json.dumps(spec(), indent=2) + "\n")
        self.stdout.write(f"wrote {path}")
