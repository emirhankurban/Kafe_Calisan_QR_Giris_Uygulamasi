from datetime import datetime, timedelta

from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator

from .auth import is_locked
from .models import AttendanceLog, Shift
from .permissions import SCREEN_GROUP

User = get_user_model()


def first_error(form):
    for errors in form.errors.values():
        if errors:
            return errors[0]
    return "Geçersiz giriş."


def split_full_name(full_name: str) -> tuple[str, str]:
    first, _, last = (full_name or "").strip().partition(" ")
    return first, last.strip()


class LoginForm(AuthenticationForm):
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "Kullanıcı adı veya şifre hatalı.",
        "locked": "Çok fazla hatalı deneme. Lütfen 15 dakika sonra tekrar deneyin.",
    }

    def clean(self):
        username = self.cleaned_data.get("username")
        if username and is_locked(username, self.request):
            raise ValidationError(self.error_messages["locked"], code="locked")
        return super().clean()


class EmployeeCreateForm(forms.Form):
    full_name = forms.CharField(label="Ad Soyad", max_length=150, required=False)
    username = forms.CharField(
        label="Kullanıcı Adı", max_length=150, validators=[UnicodeUsernameValidator()]
    )
    password = forms.CharField(
        label="Şifre",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    account_type = forms.ChoiceField(
        label="Hesap türü",
        choices=[("employee", "Çalışan"), ("screen", "Ekran (QR tableti)")],
        initial="employee",
        required=False,
    )

    def clean_username(self):
        username = self.cleaned_data["username"]
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError(f"'{username}' kullanıcı adı zaten kayıtlı.")
        return username

    def clean(self):
        cleaned = super().clean()
        username, password = cleaned.get("username"), cleaned.get("password")
        if username and password:
            first, last = split_full_name(cleaned.get("full_name"))
            candidate = User(username=username, first_name=first, last_name=last)
            try:
                validate_password(password, user=candidate)
            except ValidationError as exc:
                self.add_error("password", exc)
        return cleaned

    def save(self):
        first, last = split_full_name(self.cleaned_data["full_name"])
        user = User.objects.create_user(
            username=self.cleaned_data["username"],
            password=self.cleaned_data["password"],
            first_name=first,
            last_name=last,
            is_active=True,
        )
        if self.cleaned_data.get("account_type") == "screen":
            user.groups.add(Group.objects.get_or_create(name=SCREEN_GROUP)[0])
        return user


def active_employees():
    return (
        User.objects.filter(is_active=True, is_staff=False)
        .exclude(groups__name=SCREEN_GROUP)
        .order_by("first_name", "username")
    )


class ShiftForm(forms.ModelForm):
    class Meta:
        model = Shift
        fields = ["name", "start_time", "end_time", "grace_minutes"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        grace = self.fields["grace_minutes"]
        grace.required = False
        grace.validators.append(MaxValueValidator(120))

    def clean_grace_minutes(self):
        value = self.cleaned_data.get("grace_minutes")
        return 10 if value is None else value

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if name.replace("İ", "i").replace("I", "i").replace("ı", "i").lower() == "izinli":
            raise ValidationError("“İzinli” bir vardiya olarak eklenmez; izin gününü planda boş bırakın.")
        return name


class ManualCheckInForm(forms.Form):
    employee = forms.ModelChoiceField(
        queryset=User.objects.none(),
        label="Çalışan",
        error_messages={"required": "Manuel giriş için çalışan seçmelisiniz.",
                        "invalid_choice": "Seçilen çalışan bulunamadı."},
    )
    shift = forms.ModelChoiceField(
        queryset=Shift.objects.all(),
        label="Vardiya",
        error_messages={"required": "Manuel giriş için vardiya seçmelisiniz.",
                        "invalid_choice": "Seçilen vardiya bulunamadı."},
    )

    time = forms.TimeField(
        label="Giriş saati",
        required=False,
        input_formats=["%H:%M"],
        error_messages={"invalid": "Giriş saati anlaşılamadı."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = active_employees()

    def clean(self):
        cleaned = super().clean()
        now = timezone.localtime()
        chosen = cleaned.get("time")
        at = timezone.make_aware(datetime.combine(now.date(), chosen)) if chosen else now
        if at > now + timedelta(minutes=1):
            raise ValidationError("Giriş saati ileri bir zaman olamaz.")
        cleaned["at"] = at
        return cleaned


class ManualCheckOutForm(forms.Form):
    log_id = forms.ModelChoiceField(
        queryset=AttendanceLog.objects.filter(check_out_at__isnull=True).select_related("user"),
        error_messages={"required": "Çıkışı girilecek kayıt bulunamadı.",
                        "invalid_choice": "Çıkışı girilecek kayıt bulunamadı veya çıkışı zaten yapılmış."},
    )
    check_out_at = forms.DateTimeField(
        label="Çıkış saati",
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        error_messages={"required": "Çıkış saatini girin.", "invalid": "Çıkış saati anlaşılamadı."},
    )

    def clean(self):
        cleaned = super().clean()
        log, at = cleaned.get("log_id"), cleaned.get("check_out_at")
        if log and at:
            if at <= log.check_in_at:
                raise ValidationError("Çıkış saati giriş saatinden sonra olmalı.")
            if at > timezone.now() + timedelta(minutes=1):
                raise ValidationError("Çıkış saati ileri bir zaman olamaz.")
        return cleaned


class HistoryFilterForm(forms.Form):
    MAX_DAYS = 366

    start = forms.DateField(label="Başlangıç", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="Bitiş", widget=forms.DateInput(attrs={"type": "date"}))
    employee = forms.ModelChoiceField(
        label="Çalışan",
        queryset=User.objects.none(),
        required=False,
        empty_label="Tüm çalışanlar",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = (
            User.objects.filter(is_staff=False).exclude(groups__name=SCREEN_GROUP).order_by("first_name", "username")
        )

    @classmethod
    def for_request(cls, query):
        today = timezone.localdate()
        data = query.copy()
        data.setdefault("start", today.replace(day=1).isoformat())
        data.setdefault("end", today.isoformat())
        return cls(data)

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start"), cleaned.get("end")
        if start and end:
            if end < start:
                raise ValidationError("Bitiş tarihi başlangıçtan önce olamaz.")
            if (end - start).days >= self.MAX_DAYS:
                raise ValidationError("En fazla bir yıllık aralık seçilebilir.")
        return cleaned


class RemoveLogForm(forms.Form):
    log_id = forms.ModelChoiceField(
        queryset=AttendanceLog.objects.none(),
        error_messages={"required": "Silinecek giriş kaydı bulunamadı.",
                        "invalid_choice": "Silinecek giriş kaydı bulunamadı."},
    )

    def __init__(self, *args, today, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["log_id"].queryset = AttendanceLog.objects.filter(work_date=today).select_related("user")