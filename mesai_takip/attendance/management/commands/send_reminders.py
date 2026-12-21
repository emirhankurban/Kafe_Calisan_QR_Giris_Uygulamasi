from django.core.management.base import BaseCommand
from django.utils import timezone
from attendance import services


class Command(BaseCommand):
    help = "Eksik çıkış ve vardiya başlangıç bildirimlerini gönderir."

    def handle(self, *args, **options):
        now = timezone.now()
        missing_count = services.dispatch_missing_checkout_reminders(now)
        services.dispatch_shift_start_reminders(now, lead_minutes=30)
        self.stdout.write(
            self.style.SUCCESS(f"Kontrol tamamlandı ({now:%H:%M:%S}) - Eksik çıkış bildirimi: {missing_count}")
        )