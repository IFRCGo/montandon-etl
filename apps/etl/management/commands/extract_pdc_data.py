import logging
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from apps.etl.etl_tasks.pdc import extract_and_transform_historical_pdc_data, get_pdc_cron_anchor_ms
from apps.etl.management.commands.utils import validate_date_format

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Import data from pdc api"

    def confirm(self, message: str) -> bool:
        prompt = self.style.NOTICE(f"{message} (y/n): ")
        return input(prompt).strip().lower() == "y"

    def add_arguments(self, parser):
        parser.add_argument("--start-date", required=True, type=validate_date_format, help="Start date in YYYY-MM-DD format")
        end = parser.add_mutually_exclusive_group(required=True)
        end.add_argument("--end-date", type=validate_date_format, help="End date in YYYY-MM-DD format, excluded")
        end.add_argument(
            "--end-at-cron-anchor",
            action="store_true",
            help="End where the next cron run starts (the latest cron run's end, excluded)",
        )

    def handle(self, *args, **options):
        start_date = options["start_date"]
        end_date = options["end_date"]
        until = end_date
        end_ms = None
        if options["end_at_cron_anchor"]:
            anchor_ms = get_pdc_cron_anchor_ms()
            if anchor_ms is None:
                raise CommandError("No cron run found to end at")
            # The next cron run starts at the anchor, included
            end_ms = anchor_ms
            until = f"{datetime.fromtimestamp(anchor_ms / 1000)} (cron anchor, excluded)"

        confirm_message = f"Are you sure? This will trigger PDC import\nFROM:\t{start_date}\nTO:\t{until}\nPlease confirm"
        if not self.confirm(confirm_message):
            self.stderr.write(self.style.ERROR("Skipped...."))
            return

        extract_and_transform_historical_pdc_data(start_date=start_date, end_date=end_date, end_ms=end_ms)
        self.stdout.write(self.style.SUCCESS("Triggered successfully"))
