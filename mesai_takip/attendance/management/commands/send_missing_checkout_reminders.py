from django.core.management.base import BaseCommand
from django.utils import timezone

from attendance import services


class Command(BaseCommand):
    help = "Mesai bitiminde çıkışı yapılmamış kayıtlar için yöneticilere tek seferlik bildirim gönderir."

    def handle(self, *args, **options):
        sent = services.dispatch_missing_checkout_reminders(timezone.now())
        self.stdout.write(self.style.SUCCESS(f"Gönderilen hatırlatma sayısı: {sent}"))