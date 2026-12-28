import calendar
import json
import logging
import math
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

try:
    from pywebpush import WebPushException, webpush
except ImportError:
    webpush = None

    class WebPushException(Exception):
        pass

from .models import (
    Announcement,
    AttendanceLog,
    ChecklistTemplateItem,
    EmployeeCompensation,
    EmployeeReminderLog,
    MissingCheckoutReminderLog,
    PayrollAdjustment,
    PushSubscription,
    ShiftChecklistRecord,
    ShiftPreference,
    ShiftSwapRequest,
    WeeklyShiftPlan,
    WorkplaceSetting,
    Shift,
)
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
    if user is None:
        return "Bilinmeyen Kullanıcı"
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
    hhmm = timezone.localtime(log.check_in_at).strftime("%H:%M") if log.check_in_at else "--:--"
    if log.source == SOURCE_MANUAL:
        shift_name = log.shift.name if log.shift else "Varsayılan"
        if log.status == "on_time":
            return f"[MANUEL] {name} ({shift_name}) saat {hhmm} giriş yaptı."
        return f"[MANUEL - GEÇ] {name} ({shift_name}) saat {hhmm} giriş yaptı ({log.late_minutes} dk geç)."
    if log.status == "on_time":
        return f"{name} saat {hhmm} itibarıyla giriş yaptı."
    return f"GEÇ GİRİŞ: {name} saat {hhmm} giriş yaptı ({log.late_minutes} dk geç)."


def check_out_message(log):
    hhmm = timezone.localtime(log.check_out_at).strftime("%H:%M") if log.check_out_at else "--:--"
    worked = getattr(log, "worked_display", None) or "-"
    return f"{display_name(log.user)} saat {hhmm} çıkış yaptı. Çalışılan süre: {worked}."


def _send_push_to_subscriptions(subscriptions, title, body, url="/", ttl=3600, tag=None):
    if webpush is None:
        logger.error("Web Push HATASI: pywebpush kurulu değil!")
        return 0

    public_key = getattr(settings, "VAPID_PUBLIC_KEY", "")
    private_key = getattr(settings, "VAPID_PRIVATE_KEY", "")
    subject = getattr(settings, "VAPID_ADMIN_EMAIL", "mailto:emirhan.kurban@outlook.com")

    if not public_key or not private_key:
        logger.error("Web Push HATASI: VAPID anahtarları eksik!")
        return 0

    if not subscriptions:
        logger.info("Web Push ATLANDI: Kayıtlı aktif abonelik yok (%s)", title)
        return 0

    payload_dict = {"title": title, "body": body, "url": url}
    if tag:
        payload_dict["tag"] = tag
    payload = json.dumps(payload_dict)

    sent_count = 0
    for sub in subscriptions:
        subscription_info = sub.as_subscription_info()
        endpoint = subscription_info.get("endpoint") or sub.endpoint or ""
        parsed = urlparse(endpoint)
        vapid_claims = {"sub": subject}
        if parsed.scheme and parsed.netloc:
            vapid_claims["aud"] = f"{parsed.scheme}://{parsed.netloc}"

        try:
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=private_key,
                vapid_claims=vapid_claims,
                ttl=ttl,
                timeout=10,
            )
            sent_count += 1
            logger.info("Web Push BAŞARILI -> user=%s sub_id=%s title=%s", sub.user.username, sub.id, title)
        except WebPushException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning(
                "Web Push REDDEDİLDİ -> user=%s sub_id=%s status=%s err=%s",
                sub.user.username, sub.id, status_code, exc,
            )
            if status_code in (404, 410):
                sub.delete()
            elif status_code in (401, 403):
                logger.error("VAPID/yetki hatası (silinmedi) -> sub_id=%s status=%s", sub.id, status_code)
        except Exception as exc:
            logger.error("Web Push BEKLENMEYEN HATA -> sub_id=%s err=%s", sub.id, exc)

    return sent_count


def send_staff_push_notification(title, body, url="/", ttl=3600, tag=None):
    subs = list(PushSubscription.objects.filter(user__is_active=True, user__is_staff=True))
    return _send_push_to_subscriptions(subs, title, body, url=url, ttl=ttl, tag=tag)


def send_user_push_notification(user, title, body, url="/", ttl=3600, tag=None):
    subs = list(PushSubscription.objects.filter(user=user, user__is_active=True))
    return _send_push_to_subscriptions(subs, title, body, url=url, ttl=ttl, tag=tag)


def send_employees_push_notification(title, body, url="/", ttl=3600, tag=None):
    subs = list(
        PushSubscription.objects.filter(
            user__is_active=True,
            user__is_staff=False,
        )
    )
    return _send_push_to_subscriptions(subs, title, body, url=url, ttl=ttl, tag=tag)


def _schedule_employees_push(title, body, url="/", ttl=3600, tag=None):
    transaction.on_commit(lambda: send_employees_push_notification(title, body, url=url, ttl=ttl, tag=tag))


def _schedule_staff_push(title, body, url="/", ttl=3600, tag=None):
    transaction.on_commit(lambda: send_staff_push_notification(title, body, url=url, ttl=ttl, tag=tag))


def _schedule_user_push(user, title, body, url="/", ttl=3600, tag=None):
    transaction.on_commit(lambda: send_user_push_notification(user, title, body, url=url, ttl=ttl, tag=tag))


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
MISSING_CHECKOUT_GRACE = timedelta(hours=1)

STATE_IN = "İçeride"
STATE_OUT = "Çıktı"
STATE_MISSING_OUT = "Çıkış yok"


def shift_end_datetime(log):
    if log.shift is None or not getattr(log.shift, "end_time", None) or not getattr(log, "work_date", None):
        return None
    crosses = bool(getattr(log.shift, "crosses_midnight", False))
    end_day = log.work_date + timedelta(days=1) if crosses else log.work_date
    tz = timezone.get_current_timezone()
    return timezone.make_aware(datetime.combine(end_day, log.shift.end_time), tz)


def _reminder_deadline_datetime(log, tz):
    end_dt = shift_end_datetime(log)
    if end_dt is not None:
        return end_dt + MISSING_CHECKOUT_GRACE
    day_end = timezone.make_aware(datetime.combine(log.work_date, time(23, 59)), tz)
    return day_end + MISSING_CHECKOUT_GRACE


def missing_checkout_reminder_message(log):
    name = display_name(log.user)
    in_hhmm = timezone.localtime(log.check_in_at).strftime("%H:%M") if log.check_in_at else "--:--"
    date_str = log.work_date.strftime("%d.%m.%Y")
    if log.shift is not None and getattr(log.shift, "end_time", None):
        shift_end_hhmm = log.shift.end_time.strftime("%H:%M")
        return (
            f"{name} ({log.shift.name}, bitiş {shift_end_hhmm}) için {date_str} "
            f"girişi ({in_hhmm}) sonrası çıkış kaydı bulunmuyor."
        )
    return f"{name} için {date_str} girişi ({in_hhmm}) sonrası çıkış kaydı bulunmuyor."


def dispatch_missing_checkout_reminders(now=None):
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    since_date = local_now.date() - timedelta(days=14)

    open_logs = (
        AttendanceLog.objects.filter(
            check_out_at__isnull=True,
            work_date__gte=since_date,
            work_date__lte=local_now.date(),
            missing_checkout_reminder__isnull=True,
        )
        .select_related("user", "shift")
        .order_by("work_date", "check_in_at")
    )

    sent_count = 0
    for log in open_logs:
        try:
            deadline = _reminder_deadline_datetime(log, tz)
            if now < deadline:
                continue

            created = False
            try:
                with transaction.atomic():
                    _, created = MissingCheckoutReminderLog.objects.get_or_create(attendance_log=log)
                    if created:
                        logger.info(
                            "Eksik çıkış hatırlatması tetiklendi -> user=%s log_id=%s date=%s",
                            log.user.username,
                            log.id,
                            log.work_date,
                        )
                        _schedule_staff_push(
                            "Gün Sonu Eksik Çıkış Hatırlatması",
                            missing_checkout_reminder_message(log),
                            url="/dashboard/",
                            ttl=7200,
                            tag=f"missing-out-staff-{log.id}",
                        )
                        _schedule_user_push(
                            log.user,
                            "Çıkış QR Hatırlatması",
                            f"{log.shift.name if log.shift else 'Vardiyanız'} sona erdi. Çıkış QR kodunu okutmayı unutmayın.",
                            url="/scan/",
                            ttl=7200,
                            tag=f"missing-out-user-{log.id}",
                        )
            except IntegrityError:
                created = False

            if created:
                sent_count += 1
        except Exception as exc:
            logger.warning("Eksik çıkış hatırlatması atlandı (log_id=%s): %s", getattr(log, "id", None), exc)

    return sent_count


def dispatch_shift_start_reminders(now=None, lead_minutes=30):
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    today = local_now.date()

    plans = WeeklyShiftPlan.objects.filter(
        week_start=monday_of(today),
        day_of_week=today.weekday(),
        user__is_active=True,
        user__is_staff=False,
    ).select_related("user", "shift")

    for plan in plans:
        try:
            if not plan.shift or not getattr(plan.shift, "start_time", None):
                continue
            shift_start = timezone.make_aware(datetime.combine(today, plan.shift.start_time), tz)
            diff_minutes = (shift_start - local_now).total_seconds() / 60.0
            if not (0 < diff_minutes <= lead_minutes):
                continue
            if AttendanceLog.objects.filter(user=plan.user, work_date=today).exists():
                continue

            reminder_kind = f"shift_before_30m:{plan.shift.start_time:%H%M}"
            if EmployeeReminderLog.objects.filter(
                user=plan.user,
                work_date=today,
                kind=reminder_kind,
            ).exists():
                continue

            logger.info(
                "Vardiya hatırlatması tetiklendi -> user=%s shift=%s kind=%s diff=%.1f dk",
                plan.user.username,
                plan.shift.name,
                reminder_kind,
                diff_minutes,
            )
            sent = send_user_push_notification(
                plan.user,
                "Vardiya Hatırlatması",
                f"{plan.shift.name} vardiyanız {plan.shift.start_time:%H:%M} saatinde başlıyor.",
                url="/scan/",
                ttl=1800,
                tag=f"shift-start-{today.isoformat()}-{plan.user_id}-{plan.shift.start_time:%H%M}",
            )
            if sent > 0:
                EmployeeReminderLog.objects.get_or_create(
                    user=plan.user,
                    work_date=today,
                    kind=reminder_kind,
                )
        except Exception as exc:
            logger.warning("Vardiya başlangıç hatırlatması atlandı (plan_id=%s): %s", getattr(plan, "id", None), exc)


def dispatch_no_show_alerts(now=None, max_delay_hours=4):
    """Vardiya başlangıç (+ tolerans) saati geçmesine rağmen giriş yapmayan çalışanları yöneticilere bildirir."""
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    today = local_now.date()

    plans = WeeklyShiftPlan.objects.filter(
        week_start=monday_of(today),
        day_of_week=today.weekday(),
        user__is_active=True,
        user__is_staff=False,
    ).select_related("user", "shift")

    sent_total = 0
    for plan in plans:
        try:
            if not plan.shift or not getattr(plan.shift, "start_time", None):
                continue

            shift_start = timezone.make_aware(datetime.combine(today, plan.shift.start_time), tz)
            grace = getattr(plan.shift, "grace_minutes", 0) or 0
            deadline = shift_start + timedelta(minutes=grace)

            # Henüz vardiya/tolerans saati gelmediyse veya çok eski bir vardiyaysa atla
            if local_now < deadline:
                continue
            if local_now > shift_start + timedelta(hours=max_delay_hours):
                continue

            # Zaten giriş yapmışsa atla
            if AttendanceLog.objects.filter(user=plan.user, work_date=today).exists():
                continue

            reminder_kind = f"no_show_staff:{plan.shift.start_time:%H%M}"
            if EmployeeReminderLog.objects.filter(
                user=plan.user,
                work_date=today,
                kind=reminder_kind,
            ).exists():
                continue

            delay_minutes = max(0, int((local_now - shift_start).total_seconds() // 60))
            name = display_name(plan.user)
            logger.info(
                "Vardiyada değil uyarısı tetiklendi -> user=%s shift=%s kind=%s gecikme=%d dk",
                plan.user.username,
                plan.shift.name,
                reminder_kind,
                delay_minutes,
            )

            body = (
                f"{name}, {plan.shift.name} ({plan.shift.start_time:%H:%M}) vardiyasına "
                f"henüz giriş yapmadı ({delay_minutes} dk geçti)."
            )
            sent = send_staff_push_notification(
                "Vardiya Gelmeme Uyarısı",
                body,
                url="/dashboard/",
                ttl=3600,
                tag=f"no-show-{today.isoformat()}-{plan.user_id}-{plan.shift.start_time:%H%M}",
            )
            if sent > 0:
                EmployeeReminderLog.objects.get_or_create(
                    user=plan.user,
                    work_date=today,
                    kind=reminder_kind,
                )
                sent_total += 1
        except Exception as exc:
            logger.warning("Vardiyada değil uyarısı atlandı (plan_id=%s): %s", getattr(plan, "id", None), exc)

    return sent_total

def dispatch_shift_end_reminders(now=None, lead_minutes=30):
    """Vardiya bitişine kalan süre lead_minutes içindeyse henüz çıkmamış çalışana bildirim gönderir."""
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    today = local_now.date()
    since_date = today - timedelta(days=1)

    open_logs = (
        AttendanceLog.objects.filter(
            check_out_at__isnull=True,
            work_date__gte=since_date,
            work_date__lte=today,
            shift__isnull=False,
        )
        .select_related("user", "shift")
        .order_by("work_date", "check_in_at")
    )

    sent_total = 0
    for log in open_logs:
        try:
            if not log.user or not log.user.is_active or log.user.is_staff:
                continue
            end_dt = shift_end_datetime(log)
            if end_dt is None:
                continue

            diff_minutes = (end_dt - local_now).total_seconds() / 60.0
            if not (0 < diff_minutes <= lead_minutes):
                continue

            reminder_kind = f"shift_end_before_30m:{end_dt:%Y%m%d%H%M}"
            if EmployeeReminderLog.objects.filter(
                user=log.user,
                work_date=log.work_date,
                kind=reminder_kind,
            ).exists():
                continue

            logger.info(
                "Vardiya bitiş hatırlatması tetiklendi -> user=%s log_id=%s shift=%s diff=%.1f dk",
                log.user.username,
                log.id,
                log.shift.name,
                diff_minutes,
            )
            sent = send_user_push_notification(
                log.user,
                "Vardiya Bitiş Hatırlatması",
                f"Mesainiz dolmak üzere ({end_dt:%H:%M}), çıkarken QR okutmayı unutmayınız.",
                url="/scan/",
                ttl=1800,
                tag=f"shift-end-{log.id}-{end_dt:%Y%m%d%H%M}",
            )
            if sent > 0:
                EmployeeReminderLog.objects.get_or_create(
                    user=log.user,
                    work_date=log.work_date,
                    kind=reminder_kind,
                )
                sent_total += 1
        except Exception as exc:
            logger.warning("Vardiya bitiş hatırlatması atlandı (log_id=%s): %s", getattr(log, "id", None), exc)

    return sent_total

def dispatch_unplanned_shift_alerts(now=None, lookahead_days=2):
    """Önümüzdeki günlerde planlanmamış vardiya günü varsa yöneticilere günde 1 kez bildirim atar."""
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    today = local_now.date()

    missing_days = unplanned_days(today, days=lookahead_days)
    if not missing_days:
        return 0

    reminder_kind = f"unplanned_days_staff:{lookahead_days}d"
    if EmployeeReminderLog.objects.filter(
        user__isnull=True,
        work_date=today,
        kind=reminder_kind,
    ).exists():
        # Bazı kurulumlarda log user zorunlu olabilir; staff kullanıcı üzerinden kontrol edelim
        pass

    staff_users = list(
        get_user_model().objects.filter(is_active=True, is_staff=True).order_by("id")
    )
    if not staff_users:
        return 0

    anchor_staff = staff_users[0]
    if EmployeeReminderLog.objects.filter(
        user=anchor_staff,
        work_date=today,
        kind=reminder_kind,
    ).exists():
        return 0

    formatted_days = ", ".join(d.strftime("%d.%m (%a)") for d in missing_days[:4])
    extra = f" (+{len(missing_days) - 4} gün)" if len(missing_days) > 4 else ""
    body = f"Önümüzdeki {lookahead_days} günde planlanmamış vardiya var: {formatted_days}{extra}."

    logger.info("Planlanmamış vardiya uyarısı tetiklendi -> days=%s", [d.isoformat() for d in missing_days])
    sent = send_staff_push_notification(
        "Planlanmamış Vardiya Uyarısı",
        body,
        url="/dashboard/plan/",
        ttl=7200,
        tag=f"unplanned-shift-{today.isoformat()}",
    )
    if sent > 0:
        EmployeeReminderLog.objects.get_or_create(
            user=anchor_staff,
            work_date=today,
            kind=reminder_kind,
        )
        return 1
    return 0


def notify_weekly_plan_changes(week_start, before_plans, employees, actor=None):
    """Kaydedilen haftada vardiyası değişen çalışanlara özet push bildirimi gönderir."""
    if not employees:
        return 0

    after_plans = {
        (p.user_id, p.day_of_week): p.shift_id
        for p in WeeklyShiftPlan.objects.filter(week_start=week_start, user__in=employees)
    }

    day_short = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]
    shift_names = {s.id: s.name for s in Shift.objects.all()}
    notified_count = 0

    for emp in employees:
        changed_days = []
        for dow in range(7):
            old_sid = before_plans.get((emp.id, dow))
            new_sid = after_plans.get((emp.id, dow))
            if old_sid != new_sid:
                new_label = shift_names.get(new_sid, DAY_OFF_LABEL)
                changed_days.append(f"{day_short[dow]}: {new_label}")

        if not changed_days:
            continue

        changed_count = len(changed_days)
        body = (
            f"{week_start:%d.%m} haftası planınız güncellendi "
            f"({changed_count} gün: " + ", ".join(changed_days) + ")."
        )
        tag = f"plan-update-{week_start.isoformat()}-{emp.id}-{int(timezone.now().timestamp())}"
        _schedule_user_push(
            emp,
            "Vardiya Planı Güncellendi",
            body[:220],
            url="/plan/",
            ttl=7200,
            tag=tag,
        )
        notified_count += 1

    return notified_count

def open_night_log(user, at):
    yesterday = timezone.localtime(at).date() - timedelta(days=1)
    log = (
        AttendanceLog.objects.filter(user=user, work_date=yesterday, check_out_at__isnull=True)
        .select_related("shift", "user")
        .first()
    )
    if log and log.shift and getattr(log.shift, "crosses_midnight", False):
        end_dt = shift_end_datetime(log)
        if end_dt and at <= end_dt + NIGHT_CHECKOUT_GRACE:
            return log
    return None


def attendance_state(log, now=None):
    now = now or timezone.now()
    if log.check_out_at:
        return STATE_OUT
    end = shift_end_datetime(log)
    if end is None:
        return STATE_MISSING_OUT if log.work_date and log.work_date < timezone.localtime(now).date() else STATE_IN
    return STATE_MISSING_OUT if now > end + MISSING_CHECKOUT_GRACE else STATE_IN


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


MAX_ACCURACY_METERS = 150
UNCLEAR_LOCATION_MESSAGE = "Konumunuz net değil, birkaç saniye bekleyip tekrar deneyin."


def check_location(workplace, latitude, longitude, accuracy):
    if latitude is None or longitude is None:
        raise AttendanceError("Konum izni alınamadı.")
    if accuracy is None or accuracy > MAX_ACCURACY_METERS:
        raise AttendanceError(UNCLEAR_LOCATION_MESSAGE)
    distance = haversine_meters(latitude, longitude, workplace.latitude, workplace.longitude)
    effective_accuracy = min(accuracy, 50)
    if distance - effective_accuracy > workplace.allowed_radius_meters:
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
        return {
            "kind": "in",
            "label": _shift_label(log.shift),
            "title": "İçeridesiniz",
            "detail": f"Giriş: {prefix}{hhmm(log.check_in_at)}",
            "action": "Çıkış için okut",
        }
    if action == ACTION_CHECK_IN:
        return {
            "kind": "todo",
            "label": _shift_label(planned_shift(user, today)),
            "title": "Henüz giriş yapmadınız",
            "detail": "",
            "action": "Giriş için okut",
        }
    if action == ACTION_DONE:
        return {
            "kind": "done",
            "label": "Bugün",
            "title": "Mesai tamamlandı",
            "detail": f"{hhmm(log.check_in_at)} – {hhmm(log.check_out_at)} · {log.worked_display}",
            "action": None,
        }
    return {
        "kind": "off",
        "label": "Bugün",
        "title": "İzinlisiniz",
        "detail": "Bugün vardiyanız yok; QR ile giriş yapılamaz.",
        "action": None,
    }


def missing_checkouts(user, now=None, days=7):
    now = now or timezone.now()
    since = timezone.localtime(now).date() - timedelta(days=days)
    logs = AttendanceLog.objects.filter(user=user, check_out_at__isnull=True, work_date__gte=since).select_related("shift")
    return [log for log in logs if attendance_state(log, now) == STATE_MISSING_OUT]


EARLY_MISMATCH_THRESHOLD = timedelta(minutes=90)
SUGGEST_SHIFT_MAX_GAP_MINUTES = 120


def _minutes_diff_circular(t1, t2):
    m1 = t1.hour * 60 + t1.minute
    m2 = t2.hour * 60 + t2.minute
    diff = abs(m1 - m2)
    return min(diff, 1440 - diff)


def guess_shift_for_time(local_dt, exclude_shift=None):
    from .models import Shift

    current_time = local_dt.time()
    best_shift = None
    best_diff = None
    for sh in Shift.objects.all():
        if exclude_shift and sh.id == exclude_shift.id:
            continue
        diff = _minutes_diff_circular(current_time, sh.start_time)
        if diff <= SUGGEST_SHIFT_MAX_GAP_MINUTES and (best_diff is None or diff < best_diff):
            best_diff = diff
            best_shift = sh
    return best_shift


def is_wrong_shift_check_in(local_dt, planned_sh):
    if not planned_sh:
        return False
    shift_start = timezone.make_aware(
        datetime.combine(local_dt.date(), planned_sh.start_time),
        local_dt.tzinfo,
    )
    return local_dt < (shift_start - EARLY_MISMATCH_THRESHOLD)


def scan_attendance(user, *, qr_token, latitude, longitude, accuracy, at=None, confirm_shift_change=False):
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

    local_now = timezone.localtime(at)
    shift = planned_shift(user, local_now.date())

    if shift and is_wrong_shift_check_in(local_now, shift):
        if not confirm_shift_change:
            return "confirm_shift_change", None, (
                f"Vardiyanız {shift.name} ({shift.start_time:%H:%M}–{shift.end_time:%H:%M}) "
                f"olarak tanımlanmış. Doğru vardiyaya geldiğinize emin misiniz?"
            )
        suggested = guess_shift_for_time(local_now, exclude_shift=shift)
        log = record_check_in(user, at=at, shift=shift, source=SOURCE_QR, distance=distance)
        log.shift_mismatch = True
        log.suggested_shift = suggested
        log.save(update_fields=["shift_mismatch", "suggested_shift"])
        _schedule_staff_push(
            "Yanlış Vardiya Girişi",
            f"{display_name(user)} yanlış vardiya girişi yapıldı (Tanımlı: {shift.name}, Giriş: {local_now:%H:%M}).",
            url="/dashboard/",
        )
        return ACTION_CHECK_IN, log, "Girişiniz kaydedildi. Olası vardiya değişikliği yöneticiye bildirildi."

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
    by_cell = {(p.user_id, p.day_of_week): p.shift.name for p in plans if p.shift}
    return [
        {"name": display_name(u), "days": [by_cell.get((u.id, d), DAY_OFF_LABEL) for d in range(7)]}
        for u in users
    ]


def activity_events(limit=15):
    recent_in = (
        AttendanceLog.objects.filter(check_in_at__isnull=False)
        .select_related("user", "shift")
        .order_by("-check_in_at")[:limit]
    )
    recent_out = (
        AttendanceLog.objects.filter(check_out_at__isnull=False)
        .select_related("user", "shift")
        .order_by("-check_out_at")[:limit]
    )
    events = []
    for log in recent_in:
        if log.check_in_at is not None:
            events.append({"at": log.check_in_at, "kind": "in", "message": check_in_message(log)})
    for log in recent_out:
        if log.check_out_at is not None:
            events.append({"at": log.check_out_at, "kind": "out", "message": check_out_message(log)})
    events.sort(key=lambda event: event["at"], reverse=True)
    return events[:limit]


def activity_stamp():
    agg = AttendanceLog.objects.aggregate(count=Count("id"), last_in=Max("check_in_at"), last_out=Max("check_out_at"))
    return f"{agg['count']}|{agg['last_in']}|{agg['last_out']}"


# --- YENİ ÖZELLİK SERVİSLERİ ---


def active_announcements(today=None):
    today = today or timezone.localdate()
    return Announcement.objects.filter(is_active=True).filter(
        Q(expires_on__isnull=True) | Q(expires_on__gte=today)
    )


def ensure_default_checklist_items():
    if ChecklistTemplateItem.objects.exists():
        return
    defaults = [
        (ChecklistTemplateItem.STAGE_OPENING, "Kasa ve POS cihazları açıldı / kontrol edildi", 10),
        (ChecklistTemplateItem.STAGE_OPENING, "Bar ve salon tezgâh temizliği kontrol edildi", 20),
        (ChecklistTemplateItem.STAGE_OPENING, "Kahve makinesi ve ekipmanlar hazırlandı", 30),
        (ChecklistTemplateItem.STAGE_CLOSING, "Kasa kapanışı ve Z raporu alındı", 10),
        (ChecklistTemplateItem.STAGE_CLOSING, "Mutfak / bar ekipmanları kapatıldı ve temizlendi", 20),
        (ChecklistTemplateItem.STAGE_CLOSING, "Işıklar, klima ve kapı kilitleri kontrol edildi", 30),
    ]
    for stage, title, order in defaults:
        ChecklistTemplateItem.objects.create(stage=stage, title=title, sort_order=order)


def _shared_shift_checklist_record(log, stage):
    qs = ShiftChecklistRecord.objects.filter(
        stage=stage,
        attendance_log__work_date=log.work_date,
    ).select_related("completed_by")
    if log.shift_id:
        qs = qs.filter(attendance_log__shift_id=log.shift_id)
    else:
        qs = qs.filter(attendance_log__shift__isnull=True)
    return qs.order_by("completed_at", "id").first()


def employee_checklist_context(user, now=None):
    ensure_default_checklist_items()
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    local_now = timezone.localtime(now, tz)
    today = local_now.date()

    today_log = (
        AttendanceLog.objects.filter(user=user, work_date=today)
        .select_related("shift")
        .first()
    )
    if today_log is None:
        today_log = open_night_log(user, now)
    if today_log is None or today_log.check_out_at is not None:
        return None

    def _get_items(st):
        qs = ChecklistTemplateItem.objects.filter(is_active=True, stage=st)
        if today_log.shift_id:
            qs = qs.filter(Q(shift_id=today_log.shift_id) | Q(shift__isnull=True))
        else:
            qs = qs.filter(shift__isnull=True)
        return list(qs.order_by("sort_order", "id"))

    end_dt = shift_end_datetime(today_log)
    closing_start = (end_dt - timedelta(hours=1)) if end_dt is not None else None

    if closing_start is not None and local_now >= closing_start:
        opening_items = _get_items(ChecklistTemplateItem.STAGE_OPENING)
        opening_record = _shared_shift_checklist_record(today_log, ChecklistTemplateItem.STAGE_OPENING)
        if opening_items and opening_record is None:
            return {
                "log": today_log,
                "stage": ChecklistTemplateItem.STAGE_CLOSING,
                "stage_label": "Vardiya Çıkışı",
                "items": [],
                "record": None,
                "blocked_by_opening": True,
            }
        stage = ChecklistTemplateItem.STAGE_CLOSING
        stage_label = "Vardiya Çıkışı"
    else:
        stage = ChecklistTemplateItem.STAGE_OPENING
        stage_label = "Vardiya Girişi"

    record = _shared_shift_checklist_record(today_log, stage)
    items = _get_items(stage)
    if not items and record is None:
        return None

    return {
        "log": today_log,
        "stage": stage,
        "stage_label": stage_label,
        "items": items,
        "record": record,
        "blocked_by_opening": False,
    }


def submit_shift_checklist(*, user, log, stage, selected_ids, note=""):
    if stage not in (ChecklistTemplateItem.STAGE_OPENING, ChecklistTemplateItem.STAGE_CLOSING):
        raise AttendanceError("Geçersiz kontrol listesi aşaması.")
    if _shared_shift_checklist_record(log, stage) is not None:
        raise AttendanceError("Bu vardiya aşaması için kontrol listesi zaten onaylanmış.")

    items_qs = ChecklistTemplateItem.objects.filter(is_active=True, stage=stage)
    if log.shift_id:
        items_qs = items_qs.filter(Q(shift_id=log.shift_id) | Q(shift__isnull=True))
    else:
        items_qs = items_qs.filter(shift__isnull=True)
    items = list(items_qs)

    selected_int_ids = set()
    for raw in selected_ids:
        try:
            selected_int_ids.add(int(raw))
        except (TypeError, ValueError):
            continue

    missing_required = [it.title for it in items if it.is_required and it.id not in selected_int_ids]
    if missing_required:
        raise AttendanceError(f"Zorunlu madde eksik: {missing_required[0]}")

    completed_titles = [it.title for it in items if it.id in selected_int_ids]
    with transaction.atomic():
        if _shared_shift_checklist_record(log, stage) is not None:
            raise AttendanceError("Bu vardiya aşaması için kontrol listesi zaten onaylanmış.")
        record = ShiftChecklistRecord.objects.create(
            attendance_log=log,
            stage=stage,
            completed_items=completed_titles,
            note=note[:300],
            completed_by=user,
        )
        stage_text = "Vardiya Çıkışı" if stage == ChecklistTemplateItem.STAGE_CLOSING else "Vardiya Girişi"
        _schedule_staff_push(
            f"{stage_text} Kontrol Listesi Tamamlandı",
            f"{display_name(user)} ({len(completed_titles)}/{len(items)} madde) onayladı.",
            url="/dashboard/",
        )
    return record


def create_swap_request(*, requester, target_user, requester_date, target_date, note=""):
    today = timezone.localdate()
    if requester == target_user:
        raise AttendanceError("Kendinizle vardiya takası yapamazsınız.")
    if requester_date < today or target_date < today:
        raise AttendanceError("Geçmiş tarihler için takas talebi oluşturulamaz.")

    req_shift = planned_shift(requester, requester_date)
    tgt_shift = planned_shift(target_user, target_date)
    if not req_shift and not tgt_shift:
        raise AttendanceError("Seçilen tarihlerde iki çalışanın da planlı vardiyası bulunmuyor.")
    if req_shift and tgt_shift and req_shift.id == tgt_shift.id:
        raise AttendanceError("Seçilen tarihlerde iki çalışan da aynı vardiyada; takas talebi oluşturulamaz.")

    with transaction.atomic():
        swap = ShiftSwapRequest.objects.create(
            requester=requester,
            target_user=target_user,
            requester_date=requester_date,
            target_date=target_date,
            requester_shift=req_shift,
            target_shift=tgt_shift,
            note=(note or "").strip()[:250],
            status=ShiftSwapRequest.STATUS_PENDING_PEER,
        )
        _schedule_user_push(
            target_user,
            "Yeni Vardiya Takas Talebi",
            f"{display_name(requester)}, {requester_date:%d.%m} ile {target_date:%d.%m} vardiyasını takas etmek istiyor.",
            url="/",
        )
        _schedule_staff_push(
            "Yeni Vardiya Takas Talebi",
            f"{display_name(requester)}, {display_name(target_user)} ile "
            f"{requester_date:%d.%m} / {target_date:%d.%m} tarihleri için takas talebi oluşturdu.",
            url="/dashboard/",
        )
    return swap


def save_shift_preference(*, user, target_date, preference_type, note=""):
    with transaction.atomic():
        preference, created = ShiftPreference.objects.update_or_create(
            user=user,
            target_date=target_date,
            defaults={
                "preference_type": preference_type,
                "note": (note or "").strip(),
            },
        )
        action = "oluşturdu" if created else "güncelledi"
        _schedule_staff_push(
            "Yeni Vardiya / İzin Tercihi" if created else "Vardiya / İzin Tercihi Güncellendi",
            f"{display_name(user)}, {target_date:%d.%m.%Y} için "
            f"{preference.get_preference_type_display()} tercihini {action}.",
            url="/dashboard/plan/",
        )
    return preference, created


def cancel_swap_request(swap, *, actor):
    if swap.requester_id != actor.id:
        raise AttendanceError("Bu talebi iptal etme yetkiniz yok.")
    if not swap.is_open:
        raise AttendanceError("Sonuçlanmış bir takas talebi iptal edilemez.")
    swap.status = ShiftSwapRequest.STATUS_CANCELLED
    swap.save(update_fields=["status", "updated_at"])


def respond_swap_request_peer(swap, *, actor, accept):
    if swap.target_user_id != actor.id:
        raise AttendanceError("Bu talebi yanıtlama yetkiniz yok.")
    if swap.status != ShiftSwapRequest.STATUS_PENDING_PEER:
        raise AttendanceError("Bu talep artık arkadaş onayı aşamasında değil.")

    with transaction.atomic():
        if accept:
            swap.status = ShiftSwapRequest.STATUS_PENDING_STAFF
            swap.save(update_fields=["status", "updated_at"])
            _schedule_staff_push(
                "Vardiya Takası Yönetici Onayı Bekliyor",
                f"{display_name(swap.requester)} ↔ {display_name(swap.target_user)} ({swap.requester_date:%d.%m} / {swap.target_date:%d.%m}) takası onayınızı bekliyor.",
                url="/dashboard/",
            )
        else:
            swap.status = ShiftSwapRequest.STATUS_REJECTED
            swap.save(update_fields=["status", "updated_at"])
            _schedule_user_push(
                swap.requester,
                "Vardiya Takası Reddedildi",
                f"{display_name(swap.target_user)} vardiya takas talebinizi reddetti.",
                url="/",
            )


def decide_swap_request_staff(swap, *, approve):
    if swap.status != ShiftSwapRequest.STATUS_PENDING_STAFF:
        raise AttendanceError("Bu talep yönetici onayı aşamasında değil.")

    with transaction.atomic():
        if not approve:
            swap.status = ShiftSwapRequest.STATUS_REJECTED
            swap.save(update_fields=["status", "updated_at"])
            for person in (swap.requester, swap.target_user):
                _schedule_user_push(
                    person,
                    "Vardiya Takası Reddedildi",
                    f"{swap.requester_date:%d.%m} ↔ {swap.target_date:%d.%m} vardiya takası yönetici tarafından reddedildi.",
                    url="/",
                )
            return

        req_monday = monday_of(swap.requester_date)
        req_dow = swap.requester_date.weekday()
        tgt_monday = monday_of(swap.target_date)
        tgt_dow = swap.target_date.weekday()

        req_plan = WeeklyShiftPlan.objects.filter(
            week_start=req_monday, user=swap.requester, day_of_week=req_dow
        ).first()
        tgt_plan = WeeklyShiftPlan.objects.filter(
            week_start=tgt_monday, user=swap.target_user, day_of_week=tgt_dow
        ).first()

        req_shift_id = req_plan.shift_id if req_plan else None
        tgt_shift_id = tgt_plan.shift_id if tgt_plan else None

        if req_shift_id is None and tgt_shift_id is None:
            raise AttendanceError("Seçilen tarihlerde iki çalışanın da planlı vardiyası bulunmuyor.")
        if req_shift_id and tgt_shift_id and req_shift_id == tgt_shift_id:
            raise AttendanceError("Seçilen tarihlerde iki çalışan da aynı vardiyada; takas onaylanamaz.")

        if req_plan:
            req_plan.delete()
        if tgt_plan:
            tgt_plan.delete()

        if tgt_shift_id:
            WeeklyShiftPlan.objects.create(
                week_start=req_monday,
                user=swap.requester,
                day_of_week=req_dow,
                shift_id=tgt_shift_id,
            )
        if req_shift_id:
            WeeklyShiftPlan.objects.create(
                week_start=tgt_monday,
                user=swap.target_user,
                day_of_week=tgt_dow,
                shift_id=req_shift_id,
            )

        swap.status = ShiftSwapRequest.STATUS_APPROVED
        swap.save(update_fields=["status", "updated_at"])

        for person in (swap.requester, swap.target_user):
            _schedule_user_push(
                person,
                "Vardiya Takası Onaylandı",
                f"{swap.requester_date:%d.%m} ↔ {swap.target_date:%d.%m} vardiya takasınız onaylandı ve plana işlendi.",
                url="/",
            )


def preferences_map_for_dates(days, employees):
    if not days or not employees:
        return {}
    prefs = ShiftPreference.objects.filter(
        target_date__in=days,
        user__in=employees,
    ).select_related("user")
    return {(p.user_id, p.target_date): p for p in prefs}


def calculate_monthly_payroll(year, month, employees):
    last_day = calendar.monthrange(year, month)[1]
    start = date(year, month, 1)
    end = date(year, month, last_day)

    rates = {c.user_id: c.hourly_rate for c in EmployeeCompensation.objects.filter(user__in=employees)}

    logs = AttendanceLog.objects.filter(user__in=employees, work_date__range=(start, end))
    minutes_by_user = {u.id: 0 for u in employees}
    days_by_user = {u.id: 0 for u in employees}
    for log in logs:
        days_by_user[log.user_id] += 1
        if log.worked_minutes is not None:
            minutes_by_user[log.user_id] += log.worked_minutes

    adjustments = list(
        PayrollAdjustment.objects.filter(
            period_year=year,
            period_month=month,
            user__in=employees,
        ).select_related("user")
    )
    bonus_by_user = {u.id: Decimal("0.00") for u in employees}
    advance_by_user = {u.id: Decimal("0.00") for u in employees}
    for adj in adjustments:
        if adj.kind == PayrollAdjustment.KIND_BONUS:
            bonus_by_user[adj.user_id] += adj.amount
        else:
            advance_by_user[adj.user_id] += adj.amount

    rows = []
    total_gross = Decimal("0.00")
    total_bonus = Decimal("0.00")
    total_advance = Decimal("0.00")
    total_net = Decimal("0.00")

    for u in employees:
        mins = minutes_by_user[u.id]
        rate = rates.get(u.id, Decimal("0.00"))
        hours_decimal = Decimal(mins) / Decimal(60)
        gross = (hours_decimal * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        bonus = bonus_by_user[u.id]
        advance = advance_by_user[u.id]
        net = (gross + bonus - advance).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        total_gross += gross
        total_bonus += bonus
        total_advance += advance
        total_net += net

        rows.append(
            {
                "id": u.id,
                "employee": display_name(u),
                "days": days_by_user[u.id],
                "minutes": mins,
                "worked_display": f"{mins // 60} sa {mins % 60} dk",
                "hourly_rate": rate,
                "gross_pay": gross,
                "bonus_total": bonus,
                "advance_total": advance,
                "net_pay": net,
            }
        )

    totals = {
        "gross": total_gross,
        "bonus": total_bonus,
        "advance": total_advance,
        "net": total_net,
    }
    return rows, totals, adjustments