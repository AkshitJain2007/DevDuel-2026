from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models.functions import Now

from core.models import Replay


class Command(BaseCommand):
    help = "Remove expired replay metadata without waiting on in-flight retries."

    def handle(self, *args, **options):
        removed = 0
        while True:
            with transaction.atomic():
                ids = list(
                    Replay.objects.filter(expires_at__lte=Now())
                    .select_for_update(skip_locked=True)
                    .order_by("expires_at", "pk")
                    .values_list("pk", flat=True)[:500]
                )
                if not ids:
                    break
                count, _ = Replay.objects.filter(pk__in=ids).delete()
                removed += count
        self.stdout.write(f"Removed {removed} expired replays.")
