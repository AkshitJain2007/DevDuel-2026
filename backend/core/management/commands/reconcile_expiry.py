from django.core.management.base import BaseCommand, CommandError

from core.expiry import reconcile_due
from core.models import Quest, Run


class Command(BaseCommand):
    help = "Reconcile elapsed deadlines in bounded transactions. Schedule once per minute."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=100, help="Due IDs per page (1–100).")

    def handle(self, *args, **options):
        size = options["batch_size"]
        if not 1 <= size <= 100:
            raise CommandError("Choose a batch size between 1 and 100.")
        count = reconcile_due(runs=Run.objects.all(), quests=Quest.objects.all(), batch_size=size)
        self.stdout.write(f"Reconciled {count} transitions.")
