"""Adı "İzinli" olan vardiya kayıtlarını boş güne çevirir (karar R5, kullanıcı onayı 2026-12-02).

Kural: vardiyası olmayan gün izinlidir. "İzinli" adında gerçek bir vardiya kaydı
olursa o gün QR girişi kabul edilir ve gecikme 00:00'dan hesaplanır. Bu geçiş:
1. Böyle vardiyaya bağlı plan satırlarını siler (gün boş = İzinli olur),
2. Vardiya kaydını siler (bu vardiyaya bağlı mesai kaydı varsa vardiyası boşalır).
Geri alınamaz; çalıştırmadan önce `python manage.py yedekle` alınmalıdır.
"""

from django.db import migrations


def _is_day_off_name(name):
    # İ, I ve ı yazımlarının hepsi aynı sayılır ("İzinli", "izinli", "IZINLI").
    return (name or "").strip().replace("İ", "i").replace("I", "i").replace("ı", "i").lower() == "izinli"


def convert_day_off_shift(apps, schema_editor):
    Shift = apps.get_model("attendance", "Shift")
    WeeklyShiftPlan = apps.get_model("attendance", "WeeklyShiftPlan")
    AttendanceLog = apps.get_model("attendance", "AttendanceLog")

    ids = [shift.id for shift in Shift.objects.all() if _is_day_off_name(shift.name)]
    if not ids:
        return
    WeeklyShiftPlan.objects.filter(shift_id__in=ids).delete()
    AttendanceLog.objects.filter(shift_id__in=ids).update(shift=None)
    Shift.objects.filter(id__in=ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0007_create_screen_group"),
    ]

    operations = [
        migrations.RunPython(convert_day_off_shift, migrations.RunPython.noop),
    ]
