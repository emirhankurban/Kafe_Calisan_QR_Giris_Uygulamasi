from django.core.management.base import BaseCommand
from django.utils import timezone
from attendance import services


class Command(BaseCommand):
    help = "Eksik çıkış, vardiya başlangıç/bitiş, gelmeme ve planlanmamış vardiya bildirimlerini gönderir."

    def handle(self, *args, **options):
        now = timezone.now()
        missing_count = services.dispatch_missing_checkout_reminders(now)
        services.dispatch_shift_start_reminders(now, lead_minutes=30)
        end_count = services.dispatch_shift_end_reminders(now, lead_minutes=30)
        no_show_count = services.dispatch_no_show_alerts(now)
        unplanned_count = services.dispatch_unplanned_shift_alerts(now, lookahead_days=2)
        self.stdout.write(
            self.style.SUCCESS(
                f"Kontrol tamamlandı ({now:%H:%M:%S}) - "
                f"Eksik çıkış: {missing_count}, Bitiş: {end_count}, "
                f"Gelmeme: {no_show_count}, Planlanmamış: {unplanned_count}"
            )
        )