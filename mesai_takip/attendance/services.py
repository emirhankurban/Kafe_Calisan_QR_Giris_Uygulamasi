import json
import logging
import math
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Max
from django.utils import timezone
from pywebpush import WebPushException, webpush

from .models import AttendanceLog, PushSubscription, WeeklyShiftPlan, WorkplaceSetting
from .permissions import SCREEN_GROUP
from .qr_utils import verify_qr_payload

logger = logging.getLogger(__name__)

SOURCE_QR = AttendanceLog.SOURCE_QR
SOURCE_MANUAL = AttendanceLog.SOURCE_MANUAL
NO_SHIFT_MESSAGE = "Aktif vardiya bulunamadı."
DAY_OFF_LABEL = "İzinli"


class AttendanceError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def get_workplace():
    obj, _ = WorkplaceSetting.objects.get_or_create(id=1)
    return obj


def monday_of(day):
    return day - timedelta(days=day.weekday())


def planned_shift(user, day):
    plan = (
        WeeklyShiftPlan.objects.filter(user=user, week_start=monday_of(day), day_of_week=day.weekday())
        .select_related("shift")
        .first()
    )
    return plan.shift if plan else None


def display_name(user):
    return user.get_full_name() or user.username


def unplanned_days(start, days=7):
    dates = [start + timedelta(days=i) for i in range(days)]
    planned = {
        week_start + timedelta(days=day_of_week)
        for week_start, day_of_week in WeeklyShiftPlan.objects.filter(
            week_start__in={monday_of(d) for d in dates}, user__is_active=True, user__is_staff=False
        ).values_list("week_start", "day_of_week")
    }
    return [d for d in dates if d not in planned]


def parse_number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number) or not (low <= number <= high):
        return None
    return number


def haversine_meters(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_punctuality(local_now, shift):
    shift_dt = timezone.make_aware(datetime.combine(local_now.date(), shift.start_time), local_now.tzinfo)
    deadline = shift_dt + timedelta(minutes=shift.grace_minutes)

    if local_now <= deadline:
        return "on_time", 0
    late_minutes = max(1, int((local_now - shift_dt).total_seconds() // 60))
    return "late", late_minutes


def check_in_message(log):
    name = display_name(log.user)
    hhmm = timezone.localtime(log.check_in_at).strftime("%H:%M")
    if log.source == SOURCE_MANUAL:
        shift_name = log.shift.name if log.shift else "Varsayılan"
        if log.status == "on_time":
            return f"[MANUEL] {name} ({shift_name}) saat {hhmm} giriş yaptı."
        return f"[MANUEL - GEÇ] {name} ({shift_name}) saat {hhmm} giriş yaptı ({log.late_minutes} dk geç)."
    if log.status == "on_time":
        return f"{name} saat {hhmm} itibarıyla giriş yaptı."
    return f"GEÇ GİRİŞ: {name} saat {hhmm} giriş yaptı ({log.late_minutes} dk geç)."


def check_out_message(log):
    hhmm = timezone.localtime(log.check_out_at).strftime("%H:%M")
    return f"{display_name(log.user)} saat {hhmm} çıkış yaptı. Çalışılan süre: {log.worked_display}."


def send_staff_push_notification(title, body, url="/"):
    public_key = getattr(settings, "VAPID_PUBLIC_KEY", "")
    private_key = getattr(settings, "VAPID_PRIVATE_KEY", "")
    subject = getattr(settings, "VAPID_ADMIN_EMAIL", "mailto:admin@example.com")

    if not public_key or not private_key:
        return

    payload = json.dumps({"title": title, "body": body, "url": url})
    subscriptions = list(
        PushSubscription.objects.filter(user__is_active=True, user__is_staff=True)
    )
    for sub in subscriptions:
        try:
            webpush(
                subscription_info=sub.as_subscription_info(),
                data=payload,
                vapid_private_key=private_key,
                vapid_claims={"sub": subject},
            )
        except WebPushException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (404, 410):
                sub.delete()
            else:
                logger.warning("Web Push gönderilemedi (id=%s): %s", sub.id, exc)
        except Exception as exc:
            logger.warning("Web Push beklenmeyen hata (id=%s): %s", sub.id, exc)


def _schedule_staff_push(title, body, url="/"):
    transaction.on_commit(lambda: send_staff_push_notification(title, body, url=url))


def record_check_in(user, *, at, shift, source, distance=0.0):
    if shift is None:
        raise AttendanceError(NO_SHIFT_MESSAGE)
    local = timezone.localtime(at)
    duplicate = (
        "Bugün zaten giriş yaptınız."
        if source == SOURCE_QR
        else f"{display_name(user)} için bugün zaten giriş kaydı var."
    )
    if AttendanceLog.objects.filter(user=user, work_date=local.date()).exists():
        raise AttendanceError(duplicate)

    status, late_minutes = compute_punctuality(local, shift)
    try:
        with transaction.atomic():
            log = AttendanceLog.objects.create(
                user=user,
                shift=shift,
                work_date=local.date(),
                check_in_at=at,
                status=status,
                late_minutes=late_minutes,
                distance_meters=round(distance, 1),
                source=source,
            )
            _schedule_staff_push("Mesai Girişi", check_in_message(log), url="/")
    except IntegrityError:
        raise AttendanceError(duplicate)
    return log


def record_check_out(log, *, at):
    if log.check_out_at is not None:
        raise AttendanceError("Bu kaydın çıkışı zaten yapılmış.")
    if at <= log.check_in_at:
        raise AttendanceError("Çıkış saati giriş saatinden sonra olmalı.")
    with transaction.atomic():
        log.check_out_at = at
        log.save(update_fields=["check_out_at"])
        _schedule_staff_push("Mesai Çıkışı", check_out_message(log), url="/")
    return log


CHECKOUT_MIN_GAP = timedelta(minutes=5)
NIGHT_CHECKOUT_GRACE = timedelta(hours=4)

STATE_IN = "İçeride"
STATE_OUT = "Çıktı"
STATE_MISSING_OUT = "Çıkış yok"


def shift_end_datetime(log):
    if log.shift is None:
        return None
    end_day = log.work_date + timedelta(days=1) if log.shift.crosses_midnight else log.work_date
    return timezone.make_aware(datetime.combine(end_day, log.shift.end_time))


def open_night_log(user, at):
    yesterday = timezone.localtime(at).date() - timedelta(days=1)
    log = (
        AttendanceLog.objects.filter(user=user, work_date=yesterday, check_out_at__isnull=True)
        .select_related("shift", "user")
        .first()
    )
    if log and log.shift and log.shift.crosses_midnight and at <= shift_end_datetime(log) + NIGHT_CHECKOUT_GRACE:
        return log
    return None


def attendance_state(log, now=None):
    now = now or timezone.now()
    if log.check_out_at:
        return STATE_OUT
    end = shift_end_datetime(log)
    if end is None:
        return STATE_MISSING_OUT if log.work_date < timezone.localtime(now).date() else STATE_IN
    return STATE_MISSING_OUT if now > end + NIGHT_CHECKOUT_GRACE else STATE_IN


ACTION_CHECK_IN = "check_in"
ACTION_CHECK_OUT = "check_out"
ACTION_DONE = "done"
ACTION_NO_SHIFT = "no_shift"


def pending_action(user, at=None):
    at = at or timezone.now()
    today_log = (
        AttendanceLog.objects.filter(user=user, work_date=timezone.localtime(at).date())
        .select_related("shift")
        .first()
    )
    if today_log:
        return (ACTION_DONE if today_log.check_out_at else ACTION_CHECK_OUT), today_log
    night_log = open_night_log(user, at)
    if night_log:
        return ACTION_CHECK_OUT, night_log
    if planned_shift(user, timezone.localtime(at).date()):
        return ACTION_CHECK_IN, None
    return ACTION_NO_SHIFT, None


MAX_ACCURACY_METERS = 1000
UNCLEAR_LOCATION_MESSAGE = "Konumunuz net değil, birkaç saniye bekleyip tekrar deneyin."


def check_location(workplace, latitude, longitude, accuracy):
    if latitude is None or longitude is None:
        raise AttendanceError("Konum izni alınamadı.")
    if accuracy is None or accuracy > MAX_ACCURACY_METERS:
        raise AttendanceError(UNCLEAR_LOCATION_MESSAGE)
    distance = haversine_meters(latitude, longitude, workplace.latitude, workplace.longitude)
    if distance - accuracy > workplace.allowed_radius_meters:
        raise AttendanceError(f"İş yeri dışındasınız ({int(distance)} m).")
    return distance


def _shift_label(shift):
    return f"{shift.name} · {shift.start_time:%H:%M}–{shift.end_time:%H:%M}" if shift else ""


def employee_status(user, now=None):
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    action, log = pending_action(user, now)

    def hhmm(moment):
        return timezone.localtime(moment).strftime("%H:%M")

    if action == ACTION_CHECK_OUT:
        prefix = "dün " if log.work_date != today else ""
        return {"kind": "in", "label": _shift_label(log.shift), "title": "İçeridesiniz",
                "detail": f"Giriş: {prefix}{hhmm(log.check_in_at)}", "action": "Çıkış için okut"}
    if action == ACTION_CHECK_IN:
        return {"kind": "todo", "label": _shift_label(planned_shift(user, today)),
                "title": "Henüz giriş yapmadınız", "detail": "", "action": "Giriş için okut"}
    if action == ACTION_DONE:
        return {"kind": "done", "label": "Bugün", "title": "Mesai tamamlandı",
                "detail": f"{hhmm(log.check_in_at)} – {hhmm(log.check_out_at)} · {log.worked_display}",
                "action": None}
    return {"kind": "off", "label": "Bugün", "title": "İzinlisiniz",
            "detail": "Bugün vardiyanız yok; QR ile giriş yapılamaz.", "action": None}


def missing_checkouts(user, now=None, days=7):
    now = now or timezone.now()
    since = timezone.localtime(now).date() - timedelta(days=days)
    logs = AttendanceLog.objects.filter(user=user, check_out_at__isnull=True, work_date__gte=since).select_related("shift")
    return [log for log in logs if attendance_state(log, now) == STATE_MISSING_OUT]


def scan_attendance(user, *, qr_token, latitude, longitude, accuracy, at=None):
    workplace = get_workplace()
    at = at or timezone.now()

    if not verify_qr_payload(qr_token, workplace.id):
        raise AttendanceError("QR kodun süresi doldu veya geçersiz. Ekrandaki yeni kodu okutun.")
    distance = check_location(workplace, latitude, longitude, accuracy)

    action, log = pending_action(user, at)
    if action == ACTION_DONE:
        raise AttendanceError("Bugünkü giriş ve çıkışınız tamamlandı.")
    if action == ACTION_CHECK_OUT:
        if at - log.check_in_at < CHECKOUT_MIN_GAP:
            raise AttendanceError("Az önce giriş yaptınız. Çıkış için birkaç dakika sonra tekrar okutun.")
        record_check_out(log, at=at)
        return ACTION_CHECK_OUT, log, check_out_message(log)

    shift = planned_shift(user, timezone.localtime(at).date())
    log = record_check_in(user, at=at, shift=shift, source=SOURCE_QR, distance=distance)
    return ACTION_CHECK_IN, log, check_in_message(log)


def format_minutes(minutes):
    return f"{minutes // 60}:{minutes % 60:02d}"


def attendance_history(start, end, user=None):
    logs = (
        AttendanceLog.objects.filter(work_date__range=(start, end))
        .select_related("user", "shift")
        .order_by("work_date", "check_in_at")
    )
    if user is not None:
        logs = logs.filter(user=user)
    logs = list(logs)

    totals = {}
    for log in logs:
        row = totals.setdefault(
            log.user_id,
            {"name": display_name(log.user), "days": 0, "minutes": 0, "late_count": 0, "missing_out": 0},
        )
        row["days"] += 1
        if log.status == "late":
            row["late_count"] += 1
        if log.worked_minutes is None:
            row["missing_out"] += 1
        else:
            row["minutes"] += log.worked_minutes
    for row in totals.values():
        row["worked"] = format_minutes(row["minutes"])
    return logs, sorted(totals.values(), key=lambda row: row["name"])


def team_week_plan(monday):
    users = (
        get_user_model()
        .objects.filter(is_active=True, is_staff=False)
        .exclude(groups__name=SCREEN_GROUP)
        .order_by("first_name", "username")
    )
    plans = WeeklyShiftPlan.objects.filter(week_start=monday, user__in=users).select_related("shift")
    by_cell = {(p.user_id, p.day_of_week): p.shift.name for p in plans}
    return [
        {"name": display_name(u), "days": [by_cell.get((u.id, d), DAY_OFF_LABEL) for d in range(7)]}
        for u in users
    ]


def activity_events(limit=15):
    recent_in = AttendanceLog.objects.select_related("user", "shift").order_by("-check_in_at")[:limit]
    recent_out = (
        AttendanceLog.objects.filter(check_out_at__isnull=False)
        .select_related("user", "shift")
        .order_by("-check_out_at")[:limit]
    )
    events = [{"at": log.check_in_at, "kind": "in", "message": check_in_message(log)} for log in recent_in]
    events += [{"at": log.check_out_at, "kind": "out", "message": check_out_message(log)} for log in recent_out]
    events.sort(key=lambda event: event["at"], reverse=True)
    return events[:limit]


def activity_stamp():
    agg = AttendanceLog.objects.aggregate(count=Count("id"), last_in=Max("check_in_at"), last_out=Max("check_out_at"))
    return f"{agg['count']}|{agg['last_in']}|{agg['last_out']}"