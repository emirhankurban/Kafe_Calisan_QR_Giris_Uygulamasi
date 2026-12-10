from django.conf import settings
from django.db import models


class WorkplaceSetting(models.Model):
    name = models.CharField("İş Yeri Adı", max_length=120, default="Gölhisar Panama Şubesi")
    latitude = models.FloatField("Enlem (Latitude)", default=37.147152)
    longitude = models.FloatField("Boylam (Longitude)", default=29.509694)
    allowed_radius_meters = models.PositiveIntegerField("İzinli Mesafe (Metre)", default=100)

    def __str__(self):
        return self.name


class Shift(models.Model):
    name = models.CharField("Vardiya Adı", max_length=80)
    start_time = models.TimeField("Başlangıç Saati")
    end_time = models.TimeField("Bitiş Saati")
    grace_minutes = models.PositiveIntegerField("Geç Kalma Toleransı (Dk)", default=10)

    class Meta:
        ordering = ["start_time"]

    def __str__(self):
        return f"{self.name} ({self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')})"

    @property
    def crosses_midnight(self):
        return self.end_time < self.start_time


class WeeklyShiftPlan(models.Model):
    DAY_CHOICES = [
        (0, "Pazartesi"),
        (1, "Salı"),
        (2, "Çarşamba"),
        (3, "Perşembe"),
        (4, "Cuma"),
        (5, "Cumartesi"),
        (6, "Pazar"),
    ]

    week_start = models.DateField("Hafta Başlangıcı (Pazartesi)")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="Çalışan")
    day_of_week = models.IntegerField("Gün", choices=DAY_CHOICES)
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, verbose_name="Vardiya")

    class Meta:
        ordering = ["week_start", "day_of_week", "user__username"]
        unique_together = ("week_start", "user", "day_of_week")

    def __str__(self):
        return f"{self.user.username} - {self.get_day_of_week_display()} - {self.shift.name}"


class AttendanceLog(models.Model):
    STATUS_CHOICES = [
        ("on_time", "Zamanında"),
        ("late", "Geç Kaldı"),
    ]
    SOURCE_QR = "qr"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = [
        (SOURCE_QR, "QR"),
        (SOURCE_MANUAL, "Manuel"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="Çalışan")
    shift = models.ForeignKey(Shift, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Vardiya")
    work_date = models.DateField("Tarih")
    check_in_at = models.DateTimeField("Giriş Saati")
    check_out_at = models.DateTimeField("Çıkış Saati", null=True, blank=True)
    status = models.CharField("Durum", max_length=16, choices=STATUS_CHOICES)
    late_minutes = models.PositiveIntegerField("Geç Kalma (Dk)", default=0)
    distance_meters = models.FloatField("Mesafe (m)", default=0)
    source = models.CharField("Kaynak", max_length=10, choices=SOURCE_CHOICES, default=SOURCE_QR)

    class Meta:
        ordering = ["-check_in_at"]
        unique_together = ("user", "work_date")

    def __str__(self):
        return f"{self.user.username} - {self.work_date}"

    @property
    def worked_minutes(self):
        if not self.check_out_at:
            return None
        return int((self.check_out_at - self.check_in_at).total_seconds() // 60)

    @property
    def worked_display(self):
        minutes = self.worked_minutes
        if minutes is None:
            return ""
        return f"{minutes // 60} sa {minutes % 60} dk"


class PushSubscription(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
        verbose_name="Kullanıcı",
    )
    endpoint = models.URLField("Endpoint", unique=True, max_length=1000)
    p256dh = models.CharField("p256dh", max_length=255)
    auth = models.CharField("auth", max_length=255)
    user_agent = models.CharField("Tarayıcı Bilgisi", max_length=255, blank=True)
    created_at = models.DateTimeField("Oluşturulma", auto_now_add=True)
    updated_at = models.DateTimeField("Güncellenme", auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.user.username} - {self.endpoint[:40]}"

    def as_subscription_info(self):
        return {
            "endpoint": self.endpoint,
            "keys": {
                "p256dh": self.p256dh,
                "auth": self.auth,
            },
        }


class EmployeeDeviceLock(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="device_lock",
        verbose_name="Çalışan",
    )
    device_id = models.CharField("Cihaz Kimliği", max_length=128, blank=True, default="", db_index=True)
    device_label = models.CharField("Cihaz Bilgisi", max_length=255, blank=True, default="")
    locked_at = models.DateTimeField("Kilitlenme Zamanı", null=True, blank=True)
    updated_at = models.DateTimeField("Güncellenme", auto_now=True)

    class Meta:
        verbose_name = "Çalışan Cihaz Kilidi"
        verbose_name_plural = "Çalışan Cihaz Kilitleri"

    def __str__(self):
        return f"{self.user.username} -> {self.device_id or 'Kilitsiz'}"