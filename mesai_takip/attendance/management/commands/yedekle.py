"""SQLite veritabanının tarih damgalı yedeğini alır.

Kullanım:  python manage.py yedekle [--hedef KLASOR]
Her `migrate` öncesi çalıştırılmalıdır. Yedek, çalışan verisi ve şifre
özetleri içerir; paylaşılmamalı ve OneDrive gibi senkron klasörlere
konmamalıdır.
"""

import os
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = "SQLite veritabanının tarih damgalı bir kopyasını alır."

    def add_arguments(self, parser):
        parser.add_argument(
            "--hedef",
            default=None,
            help="Yedek klasörü. Verilmezse DJANGO_BACKUP_DIR, o da yoksa "
            "veritabanının yanındaki 'yedekler' klasörü kullanılır.",
        )

    def handle(self, *args, **options):
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3":
            raise CommandError("Bu komut yalnızca SQLite veritabanı için çalışır.")

        source = Path(db["NAME"])
        if not source.exists():
            raise CommandError(f"Veritabanı bulunamadı: {source}")

        target_dir = Path(
            options["hedef"] or os.environ.get("DJANGO_BACKUP_DIR") or source.parent / "yedekler"
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
        target = target_dir / f"{source.stem}-{stamp}.sqlite3"

        # SQLite'ın kendi yedekleme API'si: yazma sürerken bile tutarlı kopya alır.
        src_conn = sqlite3.connect(source)
        dst_conn = sqlite3.connect(target)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        self.stdout.write(self.style.SUCCESS(f"Yedek alındı: {target}"))
