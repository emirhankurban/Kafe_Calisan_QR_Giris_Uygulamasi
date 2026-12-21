from django.core.management.base import BaseCommand
from django.utils import timezone
from attendance import services


class Command(BaseCommand):
    help = "Eksik çıkış, vardiya başlangıç/bitiş ve gelmeme bildirimlerini gönderir."

    def handle(self, *args, **options):
        now = timezone.now()
        missing_count = services.dispatch_missing_checkout_reminders(now)
        services.dispatch_shift_start_reminders(now, lead_minutes=30)
        end_count = services.dispatch_shift_end_reminders(now, lead_minutes=30)
        no_show_count = services.dispatch_no_show_alerts(now)
        self.stdout.write(
            self.style.SUCCESS(
                f"Kontrol tamamlandı ({now:%H:%M:%S}) - "
                f"Eksik çıkış: {missing_count}, Vardiya bitiş: {end_count}, Gelmeme: {no_show_count}"
            )
        )