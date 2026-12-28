from datetime import datetime, timedelta
from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.utils import timezone

from .auth import is_locked
from .models import (
    Announcement,
    AttendanceLog,
    ChecklistTemplateItem,
    EmployeeCompensation,
    PayrollAdjustment,
    Shift,
    ShiftPreference,
    ShiftSwapRequest,
)
from .permissions import SCREEN_GROUP

User = get_user_model()


def first_error(form):
    for field_errors in form.errors.values():
        if field_errors:
            return field_errors[0]
    return "Form doğrulanamadı."


def active_employees():
    return (
        User.objects.filter(is_active=True, is_staff=False)
        .exclude(groups__name=SCREEN_GROUP)
        .order_by("first_name", "username")
    )


class LoginForm(AuthenticationForm):
    error_messages = {
        "invalid_login": "Kullanıcı adı veya şifre hatalı.",
        "inactive": "Bu hesap pasif.",
    }
    username = forms.CharField(
        label="Kullanıcı adı",
        widget=forms.TextInput(attrs={"autocomplete": "username", "autofocus": True}),
    )
    password = forms.CharField(
        label="Şifre",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def clean(self):
        try:
            return super().clean()
        except ValidationError:
            if is_locked(self.cleaned_data.get("username"), self.request):
                raise ValidationError("Çok fazla hatalı deneme yaptınız. Lütfen daha sonra tekrar deneyin.")
            raise


class ShiftForm(forms.ModelForm):
    grace_minutes = forms.IntegerField(
        label="Tolerans (dk)",
        required=False,
        initial=10,
        min_value=0,
        max_value=120,
        widget=forms.NumberInput(attrs={"min": 0, "max": 120, "value": 10}),
    )

    class Meta:
        model = Shift
        fields = ["name", "start_time", "end_time", "grace_minutes"]
        labels = {
            "name": "Vardiya adı",
            "start_time": "Başlangıç",
            "end_time": "Bitiş",
            "grace_minutes": "Tolerans (dk)",
        }
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Örn: Gece"}),
            "start_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "end_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "grace_minutes": forms.NumberInput(attrs={"min": 0, "max": 120, "value": 10}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["start_time"].input_formats = ["%H:%M", "%H:%M:%S"]
        self.fields["end_time"].input_formats = ["%H:%M", "%H:%M:%S"]

    def clean_grace_minutes(self):
        minutes = self.cleaned_data.get("grace_minutes")
        return self.instance._meta.get_field("grace_minutes").get_default() if minutes is None else minutes

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start_time"), cleaned.get("end_time")
        if start and end and start == end:
            raise forms.ValidationError("Başlangıç ve bitiş saati aynı olamaz.")
        return cleaned


class ManualCheckInForm(forms.Form):
    employee = forms.ModelChoiceField(
        label="Çalışan",
        queryset=User.objects.none(),
        empty_label="Çalışan seçin",
        error_messages={"required": "Çalışan seçin.", "invalid_choice": "Geçerli bir çalışan seçin."},
    )
    shift = forms.ModelChoiceField(
        label="Vardiya",
        queryset=Shift.objects.all(),
        empty_label="Vardiya seçin",
        error_messages={"required": "Vardiya seçin.", "invalid_choice": "Geçerli bir vardiya seçin."},
    )
    time = forms.TimeField(
        label="Gerçek giriş saati",
        input_formats=["%H:%M", "%H:%M:%S"],
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        error_messages={"required": "Geçerli bir saat girin.", "invalid": "Geçerli bir saat girin."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = active_employees()

    def clean(self):
        cleaned = super().clean()
        chosen_time = cleaned.get("time")
        if chosen_time:
            tz = timezone.get_current_timezone()
            today = timezone.localdate()
            check_in_at = timezone.make_aware(datetime.combine(today, chosen_time), tz)
            if check_in_at > timezone.localtime():
                self.add_error("time", "Gelecekteki bir saate giriş kaydı eklenemez.")
            else:
                cleaned["at"] = check_in_at
        return cleaned


class ManualCheckOutForm(forms.Form):
    log_id = forms.ModelChoiceField(
        queryset=AttendanceLog.objects.filter(check_out_at__isnull=True),
        error_messages={"required": "Çıkış kaydı bulunamadı.", "invalid_choice": "Bu kaydın çıkışı zaten yapılmış."},
    )
    check_out_at = forms.DateTimeField(
        input_formats=["%Y-%m-%dT%H:%M"],
        error_messages={"required": "Çıkış saati girin.", "invalid": "Geçerli bir saat girin."},
    )

    def clean_check_out_at(self):
        at = self.cleaned_data["check_out_at"]
        return timezone.make_aware(at, timezone.get_current_timezone()) if timezone.is_naive(at) else at

    def clean(self):
        cleaned = super().clean()
        log, at = cleaned.get("log_id"), cleaned.get("check_out_at")
        if log and at and at <= log.check_in_at:
            raise forms.ValidationError("Çıkış saati giriş saatinden sonra olmalı.")
        if at and at > timezone.now():
            self.add_error("check_out_at", "Gelecekteki bir saate çıkış kaydı eklenemez.")
        return cleaned


class RemoveLogForm(forms.Form):
    log_id = forms.ModelChoiceField(
        queryset=AttendanceLog.objects.none(),
        error_messages={"required": "Kayıt bulunamadı.", "invalid_choice": "Kayıt bulunamadı."},
    )

    def __init__(self, *args, today=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["log_id"].queryset = AttendanceLog.objects.filter(work_date=today or timezone.localdate())


class EmployeeCreateForm(forms.Form):
    account_type = forms.ChoiceField(
        choices=[("employee", "Çalışan"), ("screen", "Ekran (QR tableti)")],
        required=False,
        initial="employee",
    )
    username = forms.CharField(
        label="Kullanıcı adı",
        max_length=150,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "ör. ayse"}),
    )
    full_name = forms.CharField(
        label="Ad soyad",
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "ör. Ayşe Yılmaz"}),
    )
    password = forms.CharField(
        label="İlk şifre",
        min_length=4,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "en az 4 karakter"}),
    )

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("Bu kullanıcı adı zaten kayıtlı.")
        return username

    def save(self):
        full = self.cleaned_data["full_name"].strip()
        first, _, last = full.partition(" ")
        return User.objects.create_user(
            username=self.cleaned_data["username"],
            password=self.cleaned_data["password"],
            first_name=first,
            last_name=last,
            is_staff=False,
        )


class HistoryFilterForm(forms.Form):
    start = forms.DateField(
        label="Başlangıç",
        widget=forms.DateInput(attrs={"type": "date"}),
        error_messages={"required": "Başlangıç tarihi seçin.", "invalid": "Geçerli bir tarih girin."},
    )
    end = forms.DateField(
        label="Bitiş",
        widget=forms.DateInput(attrs={"type": "date"}),
        error_messages={"required": "Bitiş tarihi seçin.", "invalid": "Geçerli bir tarih girin."},
    )
    employee = forms.ModelChoiceField(
        label="Çalışan",
        queryset=User.objects.none(),
        required=False,
        empty_label="Tümü",
        error_messages={"invalid_choice": "Geçerli bir çalışan seçin."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = (
            User.objects.filter(is_staff=False).exclude(groups__name=SCREEN_GROUP).order_by("first_name", "username")
        )

    @classmethod
    def for_request(cls, params):
        if params.get("start") or params.get("end"):
            return cls(params)
        today = timezone.localdate()
        return cls({"start": (today - timedelta(days=13)).isoformat(), "end": today.isoformat()})

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start"), cleaned.get("end")
        if start and end:
            if start > end:
                raise forms.ValidationError("Başlangıç tarihi bitişten sonra olamaz.")
            if (end - start).days > 366:
                raise forms.ValidationError("En fazla 1 yıllık aralık sorgulanabilir.")
        return cleaned


class AnnouncementForm(forms.ModelForm):
    class Meta:
        model = Announcement
        fields = ["title", "body", "is_urgent", "expires_on"]
        labels = {
            "title": "Duyuru başlığı",
            "body": "Duyuru içeriği",
            "is_urgent": "Acil duyuru olarak işaretle",
            "expires_on": "Son geçerlilik tarihi (isteğe bağlı)",
        }
        widgets = {
            "title": forms.TextInput(attrs={"placeholder": "Örn: Hafta sonu yoğunluk bilgilendirmesi"}),
            "body": forms.Textarea(attrs={"rows": 2, "placeholder": "Ekibe iletilecek mesaj..."}),
            "expires_on": forms.DateInput(attrs={"type": "date"}),
        }


class ChecklistTemplateItemForm(forms.ModelForm):
    class Meta:
        model = ChecklistTemplateItem
        fields = ["stage", "shift", "title", "is_required", "sort_order"]
        labels = {
            "stage": "Aşama",
            "shift": "Vardiya (Boş = Tümü)",
            "title": "Kontrol maddesi",
            "is_required": "Zorunlu madde",
            "sort_order": "Sıra",
        }
        widgets = {
            "title": forms.TextInput(attrs={"placeholder": "Örn: Espresso makinesi temizlendi"}),
            "sort_order": forms.NumberInput(attrs={"min": 1, "max": 999, "value": 10}),
        }


class ShiftSwapCreateForm(forms.Form):
    target_user = forms.ModelChoiceField(
        label="Takas yapılacak arkadaş",
        queryset=User.objects.none(),
        empty_label="Çalışan seçin",
    )
    requester_date = forms.DateField(
        label="Benim vardiya tarihim",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    target_date = forms.DateField(
        label="Arkadaşımın vardiya tarihi",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    note = forms.CharField(
        label="Açıklama (isteğe bağlı)",
        max_length=250,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Örn: Sınavım olduğu için değiştirmek istiyorum"}),
    )

    def __init__(self, *args, exclude_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = active_employees()
        if exclude_user is not None:
            qs = qs.exclude(id=exclude_user.id)
        self.fields["target_user"].queryset = qs


class ShiftPreferenceForm(forms.ModelForm):
    class Meta:
        model = ShiftPreference
        fields = ["target_date", "preference_type", "note"]
        labels = {
            "target_date": "Tarih",
            "preference_type": "Tercih / Durum",
            "note": "Açıklama",
        }
        widgets = {
            "target_date": forms.DateInput(attrs={"type": "date"}),
            "note": forms.TextInput(attrs={"placeholder": "Örn: Sabah dersim var"}),
        }


class EmployeeRateForm(forms.Form):
    employee = forms.ModelChoiceField(
        label="Çalışan",
        queryset=User.objects.none(),
        empty_label="Çalışan seçin",
    )
    hourly_rate = forms.DecimalField(
        label="Saatlik ücret (₺)",
        min_value=Decimal("0.00"),
        max_digits=8,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.50", "placeholder": "150.00"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = active_employees()


class PayrollAdjustmentForm(forms.Form):
    employee = forms.ModelChoiceField(
        label="Çalışan",
        queryset=User.objects.none(),
        empty_label="Çalışan seçin",
    )
    kind = forms.ChoiceField(
        label="Hareket türü",
        choices=PayrollAdjustment.KIND_CHOICES,
    )
    amount = forms.DecimalField(
        label="Tutar (₺)",
        min_value=Decimal("0.01"),
        max_digits=9,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "1.00", "placeholder": "250.00"}),
    )
    note = forms.CharField(
        label="Açıklama",
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Örn: Hafta sonu prim / avans"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = active_employees()