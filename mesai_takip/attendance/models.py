from decimal import Decimal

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

    shift_mismatch = models.BooleanField("Olası Vardiya Değişikliği", default=False)
    suggested_shift = models.ForeignKey(
        Shift,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="suggested_logs",
        verbose_name="Önerilen Vardiya",
    )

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


class MissingCheckoutReminderLog(models.Model):
    attendance_log = models.OneToOneField(
        AttendanceLog,
        on_delete=models.CASCADE,
        related_name="missing_checkout_reminder",
        verbose_name="Mesai Kaydı",
    )
    sent_at = models.DateTimeField("Bildirim Zamanı", auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
        verbose_name = "Eksik Çıkış Hatırlatma Kaydı"
        verbose_name_plural = "Eksik Çıkış Hatırlatma Kayıtları"

    def __str__(self):
        return f"Hatırlatma #{self.attendance_log_id} ({self.sent_at:%d.%m.%Y %H:%M})"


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


class Announcement(models.Model):
    title = models.CharField("Başlık", max_length=160)
    body = models.TextField("İçerik")
    is_urgent = models.BooleanField("Acil Duyuru", default=False)
    is_active = models.BooleanField("Aktif", default=True)
    expires_on = models.DateField("Son Geçerlilik Tarihi", null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Yayınlayan",
    )
    created_at = models.DateTimeField("Oluşturulma", auto_now_add=True)

    class Meta:
        ordering = ["-is_urgent", "-created_at"]
        verbose_name = "Ekip Duyurusu"
        verbose_name_plural = "Ekip Duyuruları"

    def __str__(self):
        return self.title


class ChecklistTemplateItem(models.Model):
    STAGE_OPENING = "opening"
    STAGE_CLOSING = "closing"
    STAGE_CHOICES = [
        (STAGE_OPENING, "Giriş / Açılış"),
        (STAGE_CLOSING, "Çıkış / Kapanış"),
    ]

    stage = models.CharField("Aşama", max_length=16, choices=STAGE_CHOICES, default=STAGE_OPENING)
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        verbose_name="Vardiya (Boş = Tümü)",
    )
    title = models.CharField("Kontrol Maddesi", max_length=200)
    sort_order = models.PositiveIntegerField("Sıra", default=10)
    is_required = models.BooleanField("Zorunlu", default=True)
    is_active = models.BooleanField("Aktif", default=True)

    class Meta:
        ordering = ["stage", "sort_order", "id"]
        verbose_name = "Kontrol Listesi Maddesi"
        verbose_name_plural = "Kontrol Listesi Maddeleri"

    def __str__(self):
        return f"[{self.get_stage_display()}] {self.title}"


class ShiftChecklistRecord(models.Model):
    attendance_log = models.ForeignKey(
        AttendanceLog,
        on_delete=models.CASCADE,
        related_name="checklist_records",
        verbose_name="Mesai Kaydı",
    )
    stage = models.CharField("Aşama", max_length=16, choices=ChecklistTemplateItem.STAGE_CHOICES)
    completed_items = models.JSONField("Tamamlanan Maddeler", default=list)
    note = models.CharField("Teslim Notu", max_length=300, blank=True, default="")
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        verbose_name="Onaylayan",
    )
    completed_at = models.DateTimeField("Onay Zamanı", auto_now_add=True)

    class Meta:
        ordering = ["-completed_at"]
        unique_together = ("attendance_log", "stage")
        verbose_name = "Kontrol Listesi Onayı"
        verbose_name_plural = "Kontrol Listesi Onayları"

    def __str__(self):
        return f"{self.completed_by.username} - {self.get_stage_display()} ({self.attendance_log.work_date})"


class ShiftSwapRequest(models.Model):
    STATUS_PENDING_PEER = "pending_peer"
    STATUS_PENDING_STAFF = "pending_staff"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_PENDING_PEER, "Arkadaş Onayı Bekliyor"),
        (STATUS_PENDING_STAFF, "Yönetici Onayı Bekliyor"),
        (STATUS_APPROVED, "Onaylandı"),
        (STATUS_REJECTED, "Reddedildi"),
        (STATUS_CANCELLED, "İptal Edildi"),
    ]

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_swap_requests",
        verbose_name="Talep Eden",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="received_swap_requests",
        verbose_name="Değişim Yapılacak Kişi",
    )
    requester_date = models.DateField("Talep Edenin Tarihi")
    target_date = models.DateField("Hedef Çalışanın Tarihi")
    requester_shift = models.ForeignKey(
        Shift,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Talep Edenin Vardiyası",
    )
    target_shift = models.ForeignKey(
        Shift,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Hedef Çalışanın Vardiyası",
    )
    note = models.CharField("Açıklama", max_length=250, blank=True, default="")
    status = models.CharField("Durum", max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING_PEER)
    created_at = models.DateTimeField("Oluşturulma", auto_now_add=True)
    updated_at = models.DateTimeField("Güncellenme", auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Vardiya Takas Talebi"
        verbose_name_plural = "Vardiya Takas Talepleri"

    @property
    def is_open(self):
        return self.status in (self.STATUS_PENDING_PEER, self.STATUS_PENDING_STAFF)


class ShiftPreference(models.Model):
    PREF_UNAVAILABLE = "unavailable"
    PREF_MORNING = "prefer_morning"
    PREF_EVENING = "prefer_evening"
    PREF_FLEXIBLE = "flexible"

    PREFERENCE_CHOICES = [
        (PREF_UNAVAILABLE, "İzin İstiyor (Müsait Değil)"),
        (PREF_MORNING, "Sabah Vardiyası Tercihi"),
        (PREF_EVENING, "Akşam Vardiyası Tercihi"),
        (PREF_FLEXIBLE, "Esnek / Not Var"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="shift_preferences",
        verbose_name="Çalışan",
    )
    target_date = models.DateField("Tarih")
    preference_type = models.CharField(
        "Tercih Türü",
        max_length=24,
        choices=PREFERENCE_CHOICES,
        default=PREF_UNAVAILABLE,
    )
    note = models.CharField("Not", max_length=200, blank=True, default="")
    created_at = models.DateTimeField("Oluşturulma", auto_now_add=True)

    class Meta:
        ordering = ["target_date", "user__first_name"]
        unique_together = ("user", "target_date")
        verbose_name = "Çalışan Müsaitlik Tercihi"
        verbose_name_plural = "Çalışan Müsaitlik Tercihleri"


class EmployeeCompensation(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="compensation",
        verbose_name="Çalışan",
    )
    hourly_rate = models.DecimalField("Saatlik Ücret (₺)", max_digits=8, decimal_places=2, default=Decimal("0.00"))
    updated_at = models.DateTimeField("Güncellenme", auto_now=True)

    class Meta:
        verbose_name = "Saatlik Ücret"
        verbose_name_plural = "Saatlik Ücretler"


class PayrollAdjustment(models.Model):
    KIND_BONUS = "bonus"
    KIND_ADVANCE = "advance"

    KIND_CHOICES = [
        (KIND_BONUS, "Prim / Bahşiş (+)"),
        (KIND_ADVANCE, "Avans / Kesinti (-)"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="payroll_adjustments",
        verbose_name="Çalışan",
    )
    period_year = models.PositiveIntegerField("Yıl")
    period_month = models.PositiveIntegerField("Ay")
    kind = models.CharField("Tür", max_length=12, choices=KIND_CHOICES, default=KIND_BONUS)
    amount = models.DecimalField("Tutar (₺)", max_digits=9, decimal_places=2)
    note = models.CharField("Açıklama", max_length=200, blank=True, default="")
    created_at = models.DateTimeField("Oluşturulma", auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Hakediş Ek/Kesinti Hareketi"
        verbose_name_plural = "Hakediş Ek/Kesinti Hareketleri"


class EmployeeReminderLog(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    work_date = models.DateField()
    kind = models.CharField(max_length=32)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "work_date", "kind")