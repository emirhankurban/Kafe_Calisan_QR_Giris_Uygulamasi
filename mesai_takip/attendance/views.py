import calendar
import json
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.models import Group
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.contrib.messages.views import SuccessMessageMixin
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import logging
logger = logging.getLogger(__name__)

from . import services
from .device_lock import reset_user_device_lock, verify_or_bind_device
from .forms import (
    AnnouncementForm,
    ChecklistTemplateItemForm,
    EmployeeCreateForm,
    EmployeeRateForm,
    HistoryFilterForm,
    LoginForm,
    ManualCheckInForm,
    ManualCheckOutForm,
    PayrollAdjustmentForm,
    RemoveLogForm,
    ShiftForm,
    ShiftPreferenceForm,
    ShiftSwapCreateForm,
    active_employees,
    first_error,
)
from .models import (
    Announcement,
    AttendanceLog,
    ChecklistTemplateItem,
    EmployeeCompensation,
    EmployeeDeviceLock,
    PayrollAdjustment,
    PushSubscription,
    Shift,
    ShiftChecklistRecord,
    ShiftPreference,
    ShiftSwapRequest,
    WeeklyShiftPlan,
)
from .permissions import (
    SCREEN_GROUP,
    employee_api_required,
    employee_required,
    home_url_name,
    is_screen_account,
    screen_or_staff_api_required,
    screen_or_staff_required,
    staff_api_required,
    staff_required,
)
from .qr_utils import generate_qr_payload, get_seconds_remaining, qr_svg_data_uri
from .services import AttendanceError, display_name, get_workplace, monday_of, parse_number

User = get_user_model()

DAY_LABELS = dict(WeeklyShiftPlan.DAY_CHOICES)
MONTH_NAMES_TR = {
    1: "Ocak",
    2: "Şubat",
    3: "Mart",
    4: "Nisan",
    5: "Mayıs",
    6: "Haziran",
    7: "Temmuz",
    8: "Ağustos",
    9: "Eylül",
    10: "Ekim",
    11: "Kasım",
    12: "Aralık",
}
SCREEN_SESSION_SECONDS = 365 * 24 * 60 * 60

SERVICE_WORKER_JS = """self.addEventListener("push", (event) => {
  let payload = {
    title: "Mesai Takip Bildirimi",
    body: "Yeni giriş/çıkış hareketi kaydedildi.",
    url: "/",
    tag: null
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      payload = { ...payload, ...parsed };
    } catch (e) {
      payload.body = event.data.text() || payload.body;
    }
  }

  const notifTag = payload.tag || ("panama-" + Date.now() + "-" + Math.random().toString(36).slice(2, 7));

  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      data: { url: payload.url },
      tag: notifTag,
      renotify: true
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";

  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client) {
          return client.navigate(targetUrl).then((c) => (c ? c.focus() : client.focus()));
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
    })
  );
});
"""


@cache_control(max_age=3600)
def service_worker_view(request):
    return HttpResponse(SERVICE_WORKER_JS, content_type="application/javascript; charset=utf-8")


class TrimmedLoginForm(LoginForm):
    def clean_username(self):
        return (self.cleaned_data.get("username") or "").strip()


class PanamaLoginView(LoginView):
    template_name = "attendance/login.html"
    authentication_form = TrimmedLoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        allowed, error_msg = verify_or_bind_device(user, self.request)
        if not allowed:
            form.add_error(None, error_msg)
            return self.form_invalid(form)

        response = super().form_valid(form)
        if is_screen_account(self.request.user):
            self.request.session.set_expiry(SCREEN_SESSION_SECONDS)
        return response


class PanamaPasswordChangeView(SuccessMessageMixin, PasswordChangeView):
    template_name = "attendance/password_change.html"
    success_url = reverse_lazy("home")
    success_message = "Şifreniz değiştirildi."


def home_redirect(request):
    if not request.user.is_authenticated:
        return redirect("login")
    return redirect(home_url_name(request.user))


def _current_qr():
    workplace = get_workplace()
    return workplace, {
        "qr_src": qr_svg_data_uri(generate_qr_payload(workplace.id)),
        "seconds_remaining": get_seconds_remaining(),
    }


def _resolve_employee_checklist(user):
    ctx = services.employee_checklist_context(user)
    if not ctx:
        return None

    stage = (ctx.get("stage") or "").strip().lower()
    log = ctx.get("log")
    closing_stages = {"closing", "exit", "checkout", "out", "cikis"}

    if stage in closing_stages and log is not None:
        entry_stages = ["entry", "opening", "checkin", "in", "giris"]
        entry_done = ShiftChecklistRecord.objects.filter(
            attendance_log=log,
            stage__in=entry_stages,
        ).exists()

        if not entry_done:
            entry_items_qs = ChecklistTemplateItem.objects.filter(
                is_active=True,
                stage__in=entry_stages,
            )
            if getattr(log, "shift_id", None):
                entry_items_qs = entry_items_qs.filter(Q(shift_id=log.shift_id) | Q(shift__isnull=True))
            else:
                entry_items_qs = entry_items_qs.filter(shift__isnull=True)

            entry_items = list(entry_items_qs.order_by("sort_order", "id"))
            if entry_items:
                entry_stage_val = entry_items[0].stage
                return {
                    "log": log,
                    "stage": entry_stage_val,
                    "stage_label": "Vardiya Giriş",
                    "items": entry_items,
                    "record": None,
                }
            return None

    return ctx


@never_cache
@screen_or_staff_required
def qr_display_view(request):
    workplace, qr = _current_qr()
    is_screen_user = is_screen_account(request.user)
    return render(
        request,
        "attendance/qr_display.html",
        {
            "workplace": workplace,
            "is_screen_user": is_screen_user,
            **qr,
        },
    )


@never_cache
@screen_or_staff_api_required
def qr_token_api(request):
    _, qr = _current_qr()
    return JsonResponse(qr)


@employee_required
@ensure_csrf_cookie
def scan_page_view(request):
    action, log = services.pending_action(request.user)
    checklist_ctx = _resolve_employee_checklist(request.user)
    return render(
        request,
        "attendance/scan.html",
        {
            "action": action,
            "log": log,
            "checklist": checklist_ctx,
            "announcements": services.active_announcements(),
        },
    )


@employee_api_required
@require_POST
def check_in_api(request):
    allowed, error_msg = verify_or_bind_device(request.user, request)
    if not allowed:
        return JsonResponse({"ok": False, "error": error_msg}, status=403)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return JsonResponse({"ok": False, "error": "Geçersiz veri formatı."}, status=400)

    qr_token = data.get("qr_token") if isinstance(data.get("qr_token"), str) else ""
    confirm_shift_change = bool(data.get("confirm_shift_change"))
    try:
        action, _, message = services.scan_attendance(
            request.user,
            qr_token=qr_token,
            latitude=parse_number(data.get("latitude"), -90, 90),
            longitude=parse_number(data.get("longitude"), -180, 180),
            accuracy=parse_number(data.get("accuracy"), 0, 10_000_000),
            confirm_shift_change=confirm_shift_change,
        )
    except AttendanceError as exc:
        return JsonResponse({"ok": False, "error": exc.message}, status=400)

    if action == "confirm_shift_change":
        return JsonResponse({"ok": False, "needs_confirmation": True, "message": message}, status=200)

    return JsonResponse({"ok": True, "action": action, "message": message})


def _save_push_subscription(request):
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return JsonResponse({"ok": False, "error": "Geçersiz abonelik verisi."}, status=400)

    endpoint = data.get("endpoint")
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if not isinstance(endpoint, str) or not endpoint.strip():
        return JsonResponse({"ok": False, "error": "Eksik endpoint bilgisi."}, status=400)
    if not isinstance(p256dh, str) or not p256dh.strip() or not isinstance(auth, str) or not auth.strip():
        return JsonResponse({"ok": False, "error": "Eksik şifreleme anahtarı."}, status=400)

    PushSubscription.objects.update_or_create(
        endpoint=endpoint.strip(),
        defaults={
            "user": request.user,
            "p256dh": p256dh.strip(),
            "auth": auth.strip(),
            "user_agent": (request.META.get("HTTP_USER_AGENT") or "")[:255],
        },
    )
    return JsonResponse({"ok": True})


@staff_api_required
@require_POST
def push_subscribe_api(request):
    return _save_push_subscription(request)


@employee_api_required
@require_POST
def employee_push_subscribe_api(request):
    return _save_push_subscription(request)


@employee_required
def profile_view(request):
    today = timezone.localdate()
    recent_logs = AttendanceLog.objects.filter(user=request.user).select_related("shift")[:10]

    return render(
        request,
        "attendance/profile.html",
        {
            "status": services.employee_status(request.user),
            "missing": services.missing_checkouts(request.user),
            "recent_logs": recent_logs,
            "announcements": services.active_announcements(today),
            "checklist": _resolve_employee_checklist(request.user),
            "team_plan": services.team_week_plan(monday_of(today)),
            "active_emp_tab": "home",
        },
    )


@employee_required
def employee_plan_view(request):
    today = timezone.localdate()
    monday = monday_of(today)
    plans = WeeklyShiftPlan.objects.filter(user=request.user, week_start=monday).select_related("shift")
    plan_by_day = {p.day_of_week: p.shift for p in plans}

    rows = [
        {
            "day_label": label,
            "date": monday + timedelta(days=idx),
            "is_today": monday + timedelta(days=idx) == today,
            "shift": plan_by_day.get(idx),
        }
        for idx, label in WeeklyShiftPlan.DAY_CHOICES
    ]

    return render(
        request,
        "attendance/employee_plan.html",
        {
            "monday": monday,
            "rows": rows,
            "day_labels": ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"],
            "team_plan": services.team_week_plan(monday),
            "active_emp_tab": "plan",
        },
    )


@employee_required
def employee_payroll_view(request):
    employees = [request.user]
    months, selected_month = _resolve_payroll_month(request, employees)
    row = None
    adjustments = []
    if selected_month:
        rows, _, adjustments = services.calculate_monthly_payroll(
            selected_month["year"], selected_month["month"], employees
        )
        row = rows[0] if rows else None

    return render(
        request,
        "attendance/employee_payroll.html",
        {
            "months": months,
            "selected_month": selected_month,
            "payroll": row,
            "adjustments": adjustments,
            "active_emp_tab": "payroll",
        },
    )


@employee_required
def employee_swap_view(request):
    today = timezone.localdate()
    incoming_swaps = (
        ShiftSwapRequest.objects.filter(
            target_user=request.user,
            status=ShiftSwapRequest.STATUS_PENDING_PEER,
            requester_date__gte=today,
            target_date__gte=today,
        )
        .select_related("requester", "requester_shift", "target_shift")
    )
    my_swaps = (
        ShiftSwapRequest.objects.filter(Q(requester=request.user) | Q(target_user=request.user))
        .select_related("requester", "target_user", "requester_shift", "target_shift")[:10]
    )

    return render(
        request,
        "attendance/employee_swap.html",
        {
            "swap_form": ShiftSwapCreateForm(exclude_user=request.user),
            "incoming_swaps": incoming_swaps,
            "my_swaps": my_swaps,
            "active_emp_tab": "swap",
        },
    )


@employee_required
def employee_preferences_view(request):
    today = timezone.localdate()
    my_preferences = ShiftPreference.objects.filter(user=request.user, target_date__gte=today).order_by("target_date")

    return render(
        request,
        "attendance/employee_preferences.html",
        {
            "pref_form": ShiftPreferenceForm(),
            "my_preferences": my_preferences,
            "active_emp_tab": "preferences",
        },
    )


@employee_required
def employee_account_view(request):
    if request.method == "POST" and request.POST.get("action") == "update_email":
        request.user.email = (request.POST.get("email") or "").strip()
        request.user.save(update_fields=["email"])
        messages.success(request, "E-posta adresiniz güncellendi.")
        return redirect("employee_account")

    return render(
        request,
        "attendance/employee_account.html",
        {
            "status": services.employee_status(request.user),
            "VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", ""),
            "active_emp_tab": "account",
        },
    )


@employee_required
@require_POST
def employee_swap_create(request):
    form = ShiftSwapCreateForm(request.POST, exclude_user=request.user)
    if not form.is_valid():
        messages.error(request, first_error(form))
        return redirect("employee_swap")

    try:
        services.create_swap_request(
            requester=request.user,
            target_user=form.cleaned_data["target_user"],
            requester_date=form.cleaned_data["requester_date"],
            target_date=form.cleaned_data["target_date"],
            note=form.cleaned_data["note"],
        )
    except AttendanceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, "Vardiya takas talebiniz arkadaşınıza gönderildi.")
    return redirect("employee_swap")


@employee_required
@require_POST
def employee_swap_respond(request, swap_id):
    swap = get_object_or_404(ShiftSwapRequest, id=swap_id)
    decision = (request.POST.get("decision") or "").strip()
    try:
        if decision == "cancel":
            services.cancel_swap_request(swap, actor=request.user)
            messages.success(request, "Vardiya takas talebiniz iptal edildi.")
        elif decision in ("accept", "reject"):
            services.respond_swap_request_peer(swap, actor=request.user, accept=(decision == "accept"))
            if decision == "accept":
                messages.success(request, "Takas talebini kabul ettiniz. Yönetici onayına iletildi.")
            else:
                messages.success(request, "Takas talebi reddedildi.")
        else:
            messages.error(request, "Geçersiz işlem.")
    except AttendanceError as exc:
        messages.error(request, exc.message)
    return redirect("employee_swap")


@employee_required
@require_POST
def employee_preference_save(request):
    form = ShiftPreferenceForm(request.POST)
    if not form.is_valid():
        messages.error(request, first_error(form))
        return redirect("employee_preferences")

    services.save_shift_preference(
        user=request.user,
        target_date=form.cleaned_data["target_date"],
        preference_type=form.cleaned_data["preference_type"],
        note=form.cleaned_data["note"],
    )
    messages.success(request, f"{form.cleaned_data['target_date']:%d.%m.%Y} tarihi için tercihiniz kaydedildi.")
    return redirect("employee_preferences")


@employee_required
@require_POST
def employee_preference_delete(request, pref_id):
    pref = get_object_or_404(ShiftPreference, id=pref_id, user=request.user)
    pref.delete()
    messages.success(request, "Müsaitlik / izin tercihiniz kaldırıldı.")
    return redirect("employee_preferences")


@employee_required
@require_POST
def employee_checklist_submit(request):
    log_id = _int_or_none(request.POST.get("log_id"))
    stage = (request.POST.get("stage") or "").strip()
    note = (request.POST.get("note") or "").strip()
    selected_ids = request.POST.getlist("items")

    log = AttendanceLog.objects.filter(id=log_id, user=request.user).first()
    if not log:
        messages.error(request, "İlgili mesai kaydı bulunamadı.")
        return redirect("profile")

    try:
        services.submit_shift_checklist(
            user=request.user,
            log=log,
            stage=stage,
            selected_ids=selected_ids,
            note=note,
        )
    except AttendanceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, "Kontrol listesi kaydedildi ve yöneticiye iletildi.")

    next_url = request.POST.get("next") or ""
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect("profile")


@staff_required
def employees_manage_view(request):
    form = EmployeeCreateForm()

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create_employee":
            form = EmployeeCreateForm(request.POST)
            if form.is_valid():
                user = form.save()
                if form.cleaned_data["account_type"] == "screen":
                    screen_group, _ = Group.objects.get_or_create(name=SCREEN_GROUP)
                    user.groups.add(screen_group)
                messages.success(request, f"'{display_name(user)}' çalışan olarak eklendi.")
                return redirect("employees_manage")

        elif action == "toggle_employee":
            emp = User.objects.filter(id=_int_or_none(request.POST.get("user_id")), is_staff=False).first()
            if emp:
                emp.is_active = not emp.is_active
                emp.save(update_fields=["is_active"])
                messages.success(request, f"'{display_name(emp)}' durumu güncellendi.")
            return redirect("employees_manage")

        elif action == "reset_device_lock":
            emp = User.objects.filter(id=_int_or_none(request.POST.get("user_id")), is_staff=False).first()
            if emp:
                reset_user_device_lock(emp)
                messages.success(request, f"'{display_name(emp)}' cihaz kilidi sıfırlandı; yeni girişte yeni cihaz bağlanacak.")
            return redirect("employees_manage")

    employees = list(User.objects.filter(is_staff=False).prefetch_related("groups").order_by("-is_active", "username"))
    locks_by_user_id = {
        lock.user_id: lock
        for lock in EmployeeDeviceLock.objects.filter(user_id__in=[emp.id for emp in employees])
    }
    for emp in employees:
        emp.is_screen = any(group.name == SCREEN_GROUP for group in emp.groups.all())
        lock = locks_by_user_id.get(emp.id)
        emp.has_device_lock = bool(lock and lock.device_id)
        emp.device_lock_label = lock.device_label if lock else ""
        emp.device_lock_at = lock.locked_at if lock else None
    return render(request, "attendance/employees.html", {"employees": employees, "form": form})


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _shift_month(year, month, delta_months):
    idx = (year * 12 + (month - 1)) + delta_months
    new_year, rem = divmod(idx, 12)
    return new_year, rem + 1


def _month_bounds(year, month):
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _month_has_plan_entries(start_date, end_date, employees):
    if not employees:
        return False
    week_starts = sorted({monday_of(start_date + timedelta(days=i)) for i in range((end_date - start_date).days + 1)})
    plans = WeeklyShiftPlan.objects.filter(week_start__in=week_starts, user__in=employees).values_list(
        "week_start", "day_of_week"
    )
    for w_start, day_idx in plans:
        actual_date = w_start + timedelta(days=day_idx)
        if start_date <= actual_date <= end_date:
            return True
    return False


def get_available_summary_months(today, employees):
    months = []
    for offset in (-3, -2, -1):
        y, m = _month_shift_or_calc(today.year, today.month, offset)
        start_d, end_d = _month_bounds(y, m)
        months.append(
            {
                "key": f"{y:04d}-{m:02d}",
                "year": y,
                "month": m,
                "start_date": start_d,
                "end_date": end_d,
                "label": f"{MONTH_NAMES_TR[m]} {y} ({start_d:%d.%m}–{end_d:%d.%m})",
                "is_current": False,
            }
        )

    cur_start, cur_end = _month_bounds(today.year, today.month)
    months.append(
        {
            "key": f"{today.year:04d}-{today.month:02d}",
            "year": today.year,
            "month": today.month,
            "start_date": cur_start,
            "end_date": cur_end,
            "label": f"{MONTH_NAMES_TR[today.month]} {today.year} (Aktif Ay · {cur_start:%d.%m}–{cur_end:%d.%m})",
            "is_current": True,
        }
    )
    return months


def _month_shift_or_calc(year, month, delta_months):
    return _shift_month(year, month, delta_months)


def _log_stay_minutes(log, now_dt):
    if log.check_out_at:
        mins = int((log.check_out_at - log.check_in_at).total_seconds() // 60)
        return max(0, mins)
    if log.check_in_at:
        mins = int((now_dt - log.check_in_at).total_seconds() // 60)
        return max(0, mins)
    return 0


def build_actual_log_summary(year, month, employees):
    start_d, end_d = _month_bounds(year, month)
    now_dt = timezone.now()

    logs = (
        AttendanceLog.objects.filter(
            user__in=employees,
            work_date__gte=start_d,
            work_date__lte=end_d,
        )
        .select_related("shift")
        .order_by("work_date", "check_in_at")
    )

    by_user = {}
    for log in logs:
        entry = by_user.setdefault(
            log.user_id,
            {
                "log_count": 0,
                "shift_breakdowns": {},
                "total_minutes": 0,
                "open_count": 0,
            },
        )
        stay_mins = _log_stay_minutes(log, now_dt)
        shift_label = log.shift.name if log.shift else "Vardiyasız"
        entry["log_count"] += 1
        entry["shift_breakdowns"][shift_label] = entry["shift_breakdowns"].get(shift_label, 0) + stay_mins
        entry["total_minutes"] += stay_mins
        if not log.check_out_at:
            entry["open_count"] += 1

    rows = []
    for emp in employees:
        data = by_user.get(
            emp.id,
            {
                "log_count": 0,
                "shift_breakdowns": {},
                "total_minutes": 0,
                "open_count": 0,
            },
        )
        breakdown_text = (
            ", ".join(
                f"{sh_name}: {mins} dk ({_format_duration_hm(mins)})"
                for sh_name, mins in sorted(data["shift_breakdowns"].items())
            )
            if data["shift_breakdowns"]
            else "-"
        )
        rows.append(
            {
                "id": emp.id,
                "employee": display_name(emp),
                "log_count": data["log_count"],
                "shift_breakdowns": data["shift_breakdowns"],
                "breakdown_text": breakdown_text,
                "total_minutes": data["total_minutes"],
                "total_duration": _format_duration_hm(data["total_minutes"]),
                "open_count": data["open_count"],
            }
        )
    return rows


def build_month_summary(year, month, employees):
    start_d, end_d = _month_bounds(year, month)
    total_days_in_month = (end_d - start_d).days + 1
    week_starts = sorted({monday_of(start_d + timedelta(days=i)) for i in range(total_days_in_month)})

    plans = WeeklyShiftPlan.objects.filter(
        week_start__in=week_starts,
        user__in=employees,
    ).select_related("shift")
    by_user_date = {}
    for p in plans:
        actual_d = p.week_start + timedelta(days=p.day_of_week)
        if start_d <= actual_d <= end_d:
            by_user_date.setdefault(p.user_id, {})[actual_d] = p.shift

    rows = []
    for emp in employees:
        user_map = by_user_date.get(emp.id, {})
        shift_days = 0
        leave_days = 0
        total_minutes = 0
        for day_offset in range(total_days_in_month):
            d = start_d + timedelta(days=day_offset)
            sh = user_map.get(d)
            if sh:
                shift_days += 1
                total_minutes += _shift_duration_minutes(sh)
            else:
                leave_days += 1
        rows.append(
            {
                "id": emp.id,
                "employee": display_name(emp),
                "shift_days": shift_days,
                "leave_days": leave_days,
                "total_hours": _format_duration_hm(total_minutes),
            }
        )
    return rows


def get_four_full_weeks(today):
    current_monday = monday_of(today)
    blocks = []
    for week_idx in range(4):
        w_start = current_monday + timedelta(days=week_idx * 7)
        days = [w_start + timedelta(days=d) for d in range(7)]
        blocks.append(
            {
                "week_number": week_idx + 1,
                "week_start": w_start,
                "label": f"{week_idx + 1}. Hafta ({days[0]:%d.%m} - {days[-1]:%d.%m.%Y})",
                "days": days,
            }
        )
    return blocks


def save_week_days(week_start, days, employees, post_data, today, valid_shift_ids):
    for d in days:
        if d < today:
            continue
        for emp in employees:
            raw = (post_data.get(f"shift_{emp.id}_{d.isoformat()}") or "").strip()
            lookup = {"week_start": week_start, "user": emp, "day_of_week": d.weekday()}
            if not raw:
                WeeklyShiftPlan.objects.filter(**lookup).delete()
                continue
            shift_id = _int_or_none(raw)
            if shift_id in valid_shift_ids:
                WeeklyShiftPlan.objects.update_or_create(**lookup, defaults={"shift_id": shift_id})


def _shift_duration_minutes(shift):
    start_mins = shift.start_time.hour * 60 + shift.start_time.minute
    end_mins = shift.end_time.hour * 60 + shift.end_time.minute
    if end_mins <= start_mins:
        end_mins += 24 * 60
    return max(0, end_mins - start_mins)


def _format_duration_hm(total_minutes):
    hours, mins = divmod(max(0, int(total_minutes)), 60)
    return f"{hours} sa {mins:02d} dk"


def build_week_summary(week_start, employees):
    plans = WeeklyShiftPlan.objects.filter(
        week_start=week_start,
        user__in=employees,
    ).select_related("shift")
    by_user = {}
    for p in plans:
        by_user.setdefault(p.user_id, {})[p.day_of_week] = p.shift

    summary = []
    for emp in employees:
        user_map = by_user.get(emp.id, {})
        shift_days = 0
        leave_days = 0
        total_minutes = 0
        for day_idx in range(7):
            sh = user_map.get(day_idx)
            if sh:
                shift_days += 1
                total_minutes += _shift_duration_minutes(sh)
            else:
                leave_days += 1
        summary.append(
            {
                "id": emp.id,
                "employee": display_name(emp),
                "shift_days": shift_days,
                "leave_days": leave_days,
                "total_hours": _format_duration_hm(total_minutes),
            }
        )
    return summary


@staff_required
def dashboard_view(request):
    now = timezone.now()
    try:
        services.dispatch_missing_checkout_reminders(now)
    except Exception as exc:
        logger.warning("Eksik çıkış hatırlatma hatası (dashboard_view): %s", exc)
    try:
        services.dispatch_shift_start_reminders(now, lead_minutes=30)
    except Exception as exc:
        logger.warning("Vardiya başlangıç hatırlatma hatası (dashboard_view): %s", exc)
    try:
        services.dispatch_shift_end_reminders(now, lead_minutes=30)
    except Exception as exc:
        logger.warning("Vardiya bitiş hatırlatma hatası (dashboard_view): %s", exc)
    try:
        services.dispatch_no_show_alerts(now)
    except Exception as exc:
        logger.warning("Vardiyada değil uyarı hatası (dashboard_view): %s", exc)
    try:
        services.dispatch_unplanned_shift_alerts(now, lookahead_days=2)
    except Exception as exc:
        logger.warning("Planlanmamış vardiya uyarı hatası (dashboard_view): %s", exc)

    today = timezone.localtime(now).date()
    today_ctx = _today_logs_context(today)
    open_logs = _with_state(
        AttendanceLog.objects.filter(check_out_at__isnull=True).select_related("user", "shift").order_by("check_in_at")
    )

    employees = list(active_employees())
    week_blocks = get_four_full_weeks(today)
    four_week_team_plans = [
        {
            "week_number": blk["week_number"],
            "week_start": blk["week_start"],
            "label": f"{blk['week_number']}. Hafta ({blk['days'][0]:%d.%m} - {blk['days'][-1]:%d.%m})",
            "team_plan": services.team_week_plan(blk["week_start"]),
            "summary": build_week_summary(blk["week_start"], employees),
        }
        for blk in week_blocks
    ]

    pending_swaps = (
        ShiftSwapRequest.objects.filter(status=ShiftSwapRequest.STATUS_PENDING_STAFF)
        .select_related("requester", "target_user", "requester_shift", "target_shift")
        .order_by("requester_date", "created_at")
    )
    recent_checklists = (
        ShiftChecklistRecord.objects.filter(attendance_log__work_date__gte=today - timedelta(days=1))
        .select_related("completed_by", "attendance_log__shift")
        .order_by("-completed_at")[:8]
    )
    announcements = (
        Announcement.objects.filter(is_active=True)
        .filter(Q(expires_on__isnull=True) | Q(expires_on__gte=today))
        .select_related("created_by")[:8]
    )

    mismatch_logs = list(
        AttendanceLog.objects.filter(shift_mismatch=True)
        .select_related("user", "shift", "suggested_shift")
        .order_by("-check_in_at")
    )

    return render(
        request,
        "attendance/dashboard.html",
        {
            "today": today,
            **today_ctx,
            "mismatch_logs": mismatch_logs,
            "open_logs": [
                log for log in open_logs
                if log.work_date < today and log.state == services.STATE_MISSING_OUT
            ],
            "counts": {
                "in": sum(1 for log in open_logs if log.state == services.STATE_IN),
                "late": sum(1 for log in today_ctx["logs"] if log.status == "late"),
                "missing": sum(1 for log in open_logs if log.state == services.STATE_MISSING_OUT),
            },
            "shifts": Shift.objects.all(),
            "employees": employees,
            "activity": services.activity_events(),
            "activity_stamp": services.activity_stamp(),
            "unplanned_days": services.unplanned_days(today),
            "VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", ""),
            "day_labels": ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"],
            "four_week_team_plans": four_week_team_plans,
            "pending_swaps": pending_swaps,
            "recent_checklists": recent_checklists,
            "announcements": announcements,
            "announcement_form": AnnouncementForm(),
        },
    )


@staff_required
@require_POST
def dashboard_swap_decide(request, swap_id):
    swap = get_object_or_404(ShiftSwapRequest, id=swap_id)
    decision = (request.POST.get("decision") or "").strip()
    try:
        services.decide_swap_request_staff(swap, approve=(decision == "approve"))
    except AttendanceError as exc:
        messages.error(request, exc.message)
    else:
        if decision == "approve":
            messages.success(request, "Vardiya takası onaylandı ve haftalık plana otomatik işlendi.")
        else:
            messages.success(request, "Vardiya takas talebi reddedildi.")
    return redirect("dashboard")


@staff_required
@require_POST
def dashboard_announcement_create(request):
    form = AnnouncementForm(request.POST)
    if form.is_valid():
        ann = form.save(commit=False)
        ann.created_by = request.user
        if request.POST.get("auto_expire_3d") == "on":
            ann.expires_on = timezone.localdate() + timedelta(days=3)
        ann.save()
        services.send_employees_push_notification(
            f"Yeni Duyuru: {ann.title}",
            (ann.body or "Duyuru panosunu kontrol edin.")[:120],
            url="/",
        )
        messages.success(request, f"'{ann.title}' duyurusu yayınlandı.")
    else:
        messages.error(request, f"Duyuru eklenemedi: {first_error(form)}")
    return redirect("dashboard")


@staff_required
@require_POST
def dashboard_announcement_delete(request, ann_id):
    ann = get_object_or_404(Announcement, id=ann_id)
    ann.delete()
    messages.success(request, "Duyuru kaldırıldı.")
    return redirect("dashboard")


def _selected_week(value, blocks):
    number = _int_or_none(value)
    return number if number in range(1, len(blocks) + 1) else 1


def _plan_url(number, month_key=None):
    base = f"{reverse('dashboard_plan')}?hafta={number}"
    if month_key:
        return f"{base}&ay={month_key}"
    return base


@staff_required
def dashboard_plan_view(request):
    today = timezone.localdate()
    blocks = get_four_full_weeks(today)
    number = _selected_week(request.GET.get("hafta"), blocks)
    week = blocks[number - 1]
    employees = list(active_employees())
    plan_map = {
        (p.user_id, p.day_of_week): p.shift_id
        for p in WeeklyShiftPlan.objects.filter(week_start=week["week_start"], user__in=employees)
    }
    pref_map = services.preferences_map_for_dates(week["days"], employees)
    week_preferences = [
        pref_map[(emp.id, d)]
        for d in week["days"]
        for emp in employees
        if (emp.id, d) in pref_map
    ]

    days = [
        {
            "date": d,
            "label": DAY_LABELS[d.weekday()],
            "is_today": d == today,
            "is_past": d < today,
            "cells": [
                {
                    "employee": display_name(emp),
                    "field_name": f"shift_{emp.id}_{d.isoformat()}",
                    "selected": plan_map.get((emp.id, d.weekday())),
                    "preference": pref_map.get((emp.id, d)),
                }
                for emp in employees
            ],
        }
        for d in week["days"]
    ]

    summary_months = get_available_summary_months(today, employees)
    requested_month_key = (request.GET.get("ay") or "").strip()
    selected_month = next((m for m in summary_months if m["key"] == requested_month_key), None)
    if not selected_month and summary_months:
        selected_month = summary_months[-1]

    monthly_summary = (
        build_month_summary(selected_month["year"], selected_month["month"], employees)
        if selected_month
        else []
    )

    return render(
        request,
        "attendance/plan.html",
        {
            "blocks": blocks,
            "week": week,
            "number": number,
            "days": days,
            "shifts": Shift.objects.all(),
            "form": ShiftForm(),
            "employees": employees,
            "unplanned_days": services.unplanned_days(today),
            "summary_months": summary_months,
            "selected_month": selected_month,
            "monthly_summary": monthly_summary,
            "week_preferences": week_preferences,
        },
    )


@staff_required
@require_POST
def dashboard_add_shift(request):
    form = ShiftForm(request.POST)
    if form.is_valid():
        shift = form.save()
        messages.success(request, f"'{shift.name}' vardiyası eklendi.")
    else:
        messages.error(request, f"Vardiya eklenemedi: {first_error(form)}")
    return redirect(_plan_url(_int_or_none(request.POST.get("hafta")) or 1))


@staff_required
def shifts_manage_view(request):
    services.ensure_default_checklist_items()
    form = ShiftForm()
    editing_shift = None
    edit_id = _int_or_none(request.GET.get("duzenle"))
    if edit_id:
        editing_shift = Shift.objects.filter(id=edit_id).first()

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "create_shift":
            form = ShiftForm(request.POST)
            if form.is_valid():
                shift = form.save()
                messages.success(request, f"'{shift.name}' vardiyası eklendi.")
                return redirect("shifts_manage")
            messages.error(request, f"Vardiya eklenemedi: {first_error(form)}")

        elif action == "update_shift":
            target = Shift.objects.filter(id=_int_or_none(request.POST.get("shift_id"))).first()
            if not target:
                messages.error(request, "Düzenlenecek vardiya bulunamadı.")
                return redirect("shifts_manage")
            edit_form = ShiftForm(request.POST, instance=target)
            if edit_form.is_valid():
                shift = edit_form.save()
                messages.success(request, f"'{shift.name}' vardiyası güncellendi.")
                return redirect("shifts_manage")
            messages.error(request, f"Vardiya güncellenemedi: {first_error(edit_form)}")
            editing_shift = target
            form = edit_form

        elif action == "delete_shift":
            target = Shift.objects.filter(id=_int_or_none(request.POST.get("shift_id"))).first()
            if target:
                name = target.name
                target.delete()
                messages.success(request, f"'{name}' vardiyası silindi.")
            else:
                messages.error(request, "Silinecek vardiya bulunamadı.")
            return redirect("shifts_manage")

    shifts = list(Shift.objects.all())
    edit_form = ShiftForm(instance=editing_shift) if (editing_shift and request.method != "POST") else None

    return render(
        request,
        "attendance/shifts.html",
        {
            "shifts": shifts,
            "form": form,
            "editing_shift": editing_shift,
            "edit_form": edit_form or (form if editing_shift else None),
            "checklist_items": ChecklistTemplateItem.objects.filter(is_active=True),
            "checklist_form": ChecklistTemplateItemForm(),
        },
    )


@staff_required
@require_POST
def checklist_item_create(request):
    form = ChecklistTemplateItemForm(request.POST)
    if form.is_valid():
        item = form.save()
        messages.success(request, f"Kontrol maddesi eklendi: {item.title}")
    else:
        messages.error(request, f"Kontrol maddesi eklenemedi: {first_error(form)}")
    return redirect("shifts_manage")


@staff_required
@require_POST
def checklist_item_delete(request, item_id):
    item = get_object_or_404(ChecklistTemplateItem, id=item_id)
    item.delete()
    messages.success(request, "Kontrol maddesi silindi.")
    return redirect("shifts_manage")


@staff_required
@require_POST
def dashboard_save_plan(request):
    today = timezone.localdate()
    week_blocks = get_four_full_weeks(today)
    employees = list(active_employees())
    valid_shift_ids = set(Shift.objects.values_list("id", flat=True))

    if request.POST.get("action") == "save_week":
        selected = (request.POST.get("week_start_selected") or "").strip()
        blocks = [blk for blk in week_blocks if blk["week_start"].isoformat() == selected]
        if not blocks:
            messages.error(request, "Kaydedilecek hafta bulunamadı.")
            return redirect("dashboard_plan")
        success = f"{blocks[0]['label']} vardiya planı kaydedildi."
        target = _plan_url(blocks[0]["week_number"])
    else:
        blocks = week_blocks
        success = "4 haftalık vardiya planı kaydedildi."
        target = _plan_url(1)

    target_week_starts = [blk["week_start"] for blk in blocks]
    before_by_week = {
        ws: {
            (p.user_id, p.day_of_week): p.shift_id
            for p in WeeklyShiftPlan.objects.filter(week_start=ws, user__in=employees)
        }
        for ws in target_week_starts
    }

    with transaction.atomic():
        for blk in blocks:
            save_week_days(blk["week_start"], blk["days"], employees, request.POST, today, valid_shift_ids)
            services.notify_weekly_plan_changes(
                blk["week_start"],
                before_by_week[blk["week_start"]],
                employees,
                actor=request.user,
            )

    messages.success(request, success)
    return redirect(target)


@staff_required
@require_POST
def dashboard_copy_plan(request):
    today = timezone.localdate()
    week_blocks = get_four_full_weeks(today)
    employees = list(active_employees())
    valid_shift_ids = set(Shift.objects.values_list("id", flat=True))

    source_str = (request.POST.get("source_week_start") or "").strip()
    source_blk = next((blk for blk in week_blocks if blk["week_start"].isoformat() == source_str), None)
    if not source_blk:
        messages.error(request, "Kopyalanacak kaynak hafta bulunamadı.")
        return redirect("dashboard_plan")

    target_mode = (request.POST.get("target_mode") or "next_week").strip()
    source_idx = source_blk["week_number"] - 1

    if target_mode == "all_weeks":
        target_blocks = [blk for idx, blk in enumerate(week_blocks) if idx != source_idx]
        success_msg = f"{source_blk['label']} kaydedildi ve dağılımı diğer haftalara kopyalandı."
        redirect_week_number = source_blk["week_number"]
    else:
        if source_idx + 1 >= len(week_blocks):
            messages.error(request, "Seçili haftadan sonra kopyalanabilecek bir sonraki hafta yok.")
            return redirect(_plan_url(source_blk["week_number"]))
        target_blocks = [week_blocks[source_idx + 1]]
        success_msg = f"{source_blk['label']} kaydedildi ve dağılımı {target_blocks[0]['label']} haftasına kopyalandı."
        redirect_week_number = target_blocks[0]["week_number"]

    with transaction.atomic():
        save_week_days(
            source_blk["week_start"],
            source_blk["days"],
            employees,
            request.POST,
            today,
            valid_shift_ids,
        )

        source_plans = {
            (p.user_id, p.day_of_week): str(p.shift_id)
            for p in WeeklyShiftPlan.objects.filter(
                week_start=source_blk["week_start"],
                user__in=employees,
                shift_id__in=valid_shift_ids,
            )
        }

        for target_blk in target_blocks:
            synthetic_post = {}
            for d in target_blk["days"]:
                if d < today:
                    continue
                for emp in employees:
                    shift_val = source_plans.get((emp.id, d.weekday()), "")
                    synthetic_post[f"shift_{emp.id}_{d.isoformat()}"] = shift_val
            save_week_days(
                target_blk["week_start"],
                target_blk["days"],
                employees,
                synthetic_post,
                today,
                valid_shift_ids,
            )

    messages.success(request, success_msg)
    return redirect(_plan_url(redirect_week_number))


@staff_required
@require_POST
def dashboard_manual_check_in(request):
    form = ManualCheckInForm(request.POST)
    if not form.is_valid():
        messages.error(request, first_error(form))
        return redirect("dashboard")

    employee, shift = form.cleaned_data["employee"], form.cleaned_data["shift"]
    try:
        services.record_check_in(employee, at=form.cleaned_data["at"], shift=shift, source=services.SOURCE_MANUAL)
    except AttendanceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, f"{display_name(employee)}, {shift.name} vardiyasına manuel olarak eklendi.")
    return redirect("dashboard")


def _with_state(logs):
    now = timezone.now()
    logs = list(logs)
    for log in logs:
        log.state = services.attendance_state(log, now)
    return logs


def _today_logs_context(today):
    return {
        "logs": _with_state(AttendanceLog.objects.filter(work_date=today).select_related("user", "shift")),
        "now_input": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
    }


@staff_required
@require_POST
def dashboard_manual_check_out(request):
    form = ManualCheckOutForm(request.POST)
    if not form.is_valid():
        messages.error(request, first_error(form))
        return redirect("dashboard")

    log, at = form.cleaned_data["log_id"], form.cleaned_data["check_out_at"]
    try:
        services.record_check_out(log, at=at)
    except AttendanceError as exc:
        messages.error(request, exc.message)
    else:
        local = timezone.localtime(at)
        messages.success(
            request, f"{display_name(log.user)} için çıkış {local:%d.%m %H:%M} olarak kaydedildi."
        )
    return redirect("dashboard")


@staff_required
@require_POST
def dashboard_remove_log(request):
    form = RemoveLogForm(request.POST, today=timezone.localdate())
    if form.is_valid():
        log = form.cleaned_data["log_id"]
        name = display_name(log.user)
        log.delete()
        messages.success(request, f"{name} için bugünkü giriş kaydı çıkarıldı.")
    else:
        messages.error(request, first_error(form))
    return redirect("dashboard")


@staff_required
@require_POST
def dashboard_change_log_shift(request):
    log_id = _int_or_none(request.POST.get("log_id"))
    log = get_object_or_404(AttendanceLog, id=log_id)
    new_shift = log.suggested_shift
    if not new_shift:
        messages.error(request, "Bu kayıt için önerilen vardiya bulunamadı.")
        return redirect("dashboard")

    local_in = timezone.localtime(log.check_in_at)
    status, late_minutes = services.compute_punctuality(local_in, new_shift)
    week_start = monday_of(log.work_date)
    day_of_week = log.work_date.weekday()

    with transaction.atomic():
        log.shift = new_shift
        log.status = status
        log.late_minutes = late_minutes
        log.shift_mismatch = False
        log.suggested_shift = None
        log.save(
            update_fields=[
                "shift",
                "status",
                "late_minutes",
                "shift_mismatch",
                "suggested_shift",
            ]
        )

        WeeklyShiftPlan.objects.update_or_create(
            week_start=week_start,
            user=log.user,
            day_of_week=day_of_week,
            defaults={"shift": new_shift},
        )

    messages.success(
        request,
        f"{display_name(log.user)} vardiyası '{new_shift.name}' olarak güncellendi ve haftalık plana işlendi.",
    )
    return redirect("dashboard")


@staff_required
@require_POST
def dashboard_delete_mismatch_log(request):
    log_id = _int_or_none(request.POST.get("log_id"))
    log = get_object_or_404(AttendanceLog, id=log_id)
    name = display_name(log.user)
    log.delete()
    messages.success(request, f"{name} için hatalı giriş kaydı silindi.")
    return redirect("dashboard")


def _resolve_payroll_month(request, employees):
    today = timezone.localdate()
    months = get_available_summary_months(today, employees)
    requested_key = (request.GET.get("ay") or request.POST.get("ay") or "").strip()
    selected = next((m for m in months if m["key"] == requested_key), None)
    if not selected and months:
        selected = months[-1]
    return months, selected


@staff_required
def payroll_view(request):
    employees = list(active_employees())
    months, selected_month = _resolve_payroll_month(request, employees)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        redirect_url = f"{reverse('payroll')}?ay={selected_month['key']}" if selected_month else reverse("payroll")

        if action == "save_rate":
            rate_form = EmployeeRateForm(request.POST)
            if rate_form.is_valid():
                emp = rate_form.cleaned_data["employee"]
                rate = rate_form.cleaned_data["hourly_rate"]
                EmployeeCompensation.objects.update_or_create(
                    user=emp,
                    defaults={"hourly_rate": rate},
                )
                messages.success(request, f"{display_name(emp)} için saatlik ücret {rate} ₺ olarak güncellendi.")
            else:
                messages.error(request, first_error(rate_form))
            return redirect(redirect_url)

        elif action == "add_adjustment":
            adj_form = PayrollAdjustmentForm(request.POST)
            if adj_form.is_valid() and selected_month:
                PayrollAdjustment.objects.create(
                    user=adj_form.cleaned_data["employee"],
                    period_year=selected_month["year"],
                    period_month=selected_month["month"],
                    kind=adj_form.cleaned_data["kind"],
                    amount=adj_form.cleaned_data["amount"],
                    note=adj_form.cleaned_data["note"].strip(),
                )
                messages.success(request, "Prim / avans hareketi hakediş tablosuna eklendi.")
            else:
                messages.error(request, first_error(adj_form))
            return redirect(redirect_url)

        elif action == "delete_adjustment":
            adj = PayrollAdjustment.objects.filter(id=_int_or_none(request.POST.get("adj_id"))).first()
            if adj:
                adj.delete()
                messages.success(request, "Prim / avans kaydı silindi.")
            return redirect(redirect_url)

    rows, totals, adjustments = (
        services.calculate_monthly_payroll(selected_month["year"], selected_month["month"], employees)
        if selected_month
        else ([], {"gross": Decimal("0.00"), "bonus": Decimal("0.00"), "advance": Decimal("0.00"), "net": Decimal("0.00")}, [])
    )

    return render(
        request,
        "attendance/payroll.html",
        {
            "months": months,
            "selected_month": selected_month,
            "rows": rows,
            "totals": totals,
            "adjustments": adjustments,
            "rate_form": EmployeeRateForm(),
            "adj_form": PayrollAdjustmentForm(),
        },
    )


@staff_required
def export_payroll_excel(request):
    employees = list(active_employees())
    _, selected_month = _resolve_payroll_month(request, employees)
    if not selected_month:
        messages.error(request, "Dönem bulunamadı.")
        return redirect("payroll")

    rows, totals, _ = services.calculate_monthly_payroll(selected_month["year"], selected_month["month"], employees)
    workplace = get_workplace()
    month_title_tr = f"{MONTH_NAMES_TR[selected_month['month']]} {selected_month['year']}"
    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Aylik Hakedis"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_navy = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_border = Border(left=thin_side, right=thin_side, top=med_navy, bottom=med_navy)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    subtitle_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_fill = PatternFill(start_color="065F46", end_color="065F46", fill_type="solid")
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="334155")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    ok_font = Font(name="Calibri", size=10, bold=True, color="166534")

    headers = [
        "Çalışan Adı Soyadı",
        "Çalışılan Gün",
        "Toplam Süre",
        "Saatlik Ücret (₺)",
        "Brüt Hakediş (₺)",
        "Prim / Ek (+₺)",
        "Avans / Kesinti (-₺)",
        "Net Ödenecek (₺)",
    ]
    total_cols = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    c_title = ws.cell(row=1, column=1, value=f"{workplace.name} — {month_title_tr} Hakediş Tablosu")
    c_title.font = title_font
    c_title.fill = title_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    c_sub = ws.cell(row=2, column=1, value=f"Dönem: {month_title_tr}   |   Rapor Tarihi: {now_str}")
    c_sub.font = subtitle_font
    c_sub.fill = subtitle_fill
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    ws.row_dimensions[3].height = 24
    for c_idx, h_text in enumerate(headers, start=1):
        h_cell = ws.cell(row=3, column=c_idx, value=h_text)
        h_cell.font = header_font
        h_cell.fill = header_fill
        h_cell.border = header_border
        h_cell.alignment = Alignment(horizontal="left" if c_idx == 1 else "center", vertical="center", indent=1 if c_idx == 1 else 0)

    cur_row = 4
    for idx, r in enumerate(rows):
        row_fill = white_fill if idx % 2 == 0 else zebra_fill
        vals = [
            r["employee"],
            r["days"],
            r["worked_display"],
            float(r["hourly_rate"]),
            float(r["gross_pay"]),
            float(r["bonus_total"]),
            float(r["advance_total"]),
            float(r["net_pay"]),
        ]
        ws.row_dimensions[cur_row].height = 22
        for c_idx, val in enumerate(vals, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=val)
            cell.border = cell_border
            cell.fill = ok_fill if c_idx == 8 else row_fill
            cell.font = ok_font if c_idx == 8 else (bold_font if c_idx == 1 else body_font)
            if c_idx >= 4:
                cell.number_format = '#,##0.00 "₺"'
            cell.alignment = Alignment(horizontal="left" if c_idx == 1 else "center", vertical="center", indent=1 if c_idx == 1 else 0)
        cur_row += 1

    # Toplam satırı
    ws.row_dimensions[cur_row].height = 24
    sum_vals = [
        "GENEL TOPLAM",
        "",
        "",
        "",
        float(totals["gross"]),
        float(totals["bonus"]),
        float(totals["advance"]),
        float(totals["net"]),
    ]
    for c_idx, val in enumerate(sum_vals, start=1):
        cell = ws.cell(row=cur_row, column=c_idx, value=val)
        cell.border = header_border
        cell.fill = subtitle_fill
        cell.font = bold_font
        if c_idx >= 5:
            cell.number_format = '#,##0.00 "₺"'
        cell.alignment = Alignment(horizontal="left" if c_idx == 1 else "center", vertical="center", indent=1 if c_idx == 1 else 0)

    widths = {1: 26, 2: 14, 3: 18, 4: 18, 5: 18, 6: 16, 7: 18, 8: 20}
    for c_idx, width in widths.items():
        ws.column_dimensions[get_column_letter(c_idx)].width = width

    ws.freeze_panes = "A4"
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="aylik_hakedis_{selected_month["key"]}.xlsx"'
    wb.save(response)
    return response


@staff_required
def export_weekly_plan_excel(request):
    workplace = get_workplace()
    today = timezone.localdate()
    all_week_blocks = get_four_full_weeks(today)

    raw_week = _int_or_none(request.GET.get("hafta"))
    if raw_week in range(1, len(all_week_blocks) + 1):
        week_blocks = [all_week_blocks[raw_week - 1]]
        sheet_title = f"{raw_week}. Hafta Vardiya"
        heading_title = f"{workplace.name} — {week_blocks[0]['label']} Vardiya Planı"
        period_note = f"{week_blocks[0]['label']} (Pazartesi–Pazar)"
        file_name = f"haftalik_vardiya_plani_{raw_week}_hafta_{today}.xlsx"
    else:
        week_blocks = all_week_blocks
        sheet_title = "4 Haftalik Vardiya"
        heading_title = f"{workplace.name} — 4 Haftalık Vardiya Planı"
        period_start = week_blocks[0]["days"][0].strftime("%d.%m.%Y")
        period_end = week_blocks[-1]["days"][-1].strftime("%d.%m.%Y")
        period_note = f"Dönem: {period_start} - {period_end} (Pazartesi–Pazar, 4 Hafta)"
        file_name = f"4_haftalik_vardiya_plani_{today}.xlsx"

    week_starts = [blk["week_start"] for blk in week_blocks]

    employees = list(active_employees())
    plans = WeeklyShiftPlan.objects.filter(
        week_start__in=week_starts,
        user__in=employees,
    ).select_related("shift")
    plan_map = {(p.week_start, p.user_id, p.day_of_week): p.shift for p in plans}

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_navy = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_border = Border(left=thin_side, right=thin_side, top=med_navy, bottom=med_navy)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    subtitle_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    emp_header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    emp_col_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    unassigned_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    assigned_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    leave_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
    past_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")

    week_banner_fills = [
        PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid"),
        PatternFill(start_color="E0E7FF", end_color="E0E7FF", fill_type="solid"),
        PatternFill(start_color="CCFBF1", end_color="CCFBF1", fill_type="solid"),
        PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
    ]
    day_header_fills = [
        PatternFill(start_color="1D4ED8", end_color="1D4ED8", fill_type="solid"),
        PatternFill(start_color="3730A3", end_color="3730A3", fill_type="solid"),
        PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid"),
        PatternFill(start_color="B45309", end_color="B45309", fill_type="solid"),
    ]

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="334155")
    week_banner_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    emp_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    assigned_font = Font(name="Calibri", size=10, bold=True, color="166534")
    leave_font = Font(name="Calibri", size=10, bold=True, color="1E40AF")
    unassigned_font = Font(name="Calibri", size=10, italic=True, color="64748B")
    past_font = Font(name="Calibri", size=10, color="64748B")

    total_cols = 1 + len(week_blocks) * 7

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    c_title = ws.cell(row=1, column=1, value=heading_title)
    c_title.font = title_font
    c_title.fill = title_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    c_sub = ws.cell(
        row=2,
        column=1,
        value=f"{period_note}   |   Rapor Tarihi: {now_str}",
    )
    c_sub.font = subtitle_font
    c_sub.fill = subtitle_fill
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    c_emp_grp = ws.cell(row=3, column=1, value="PERSONEL")
    c_emp_grp.font = week_banner_font
    c_emp_grp.fill = subtitle_fill
    c_emp_grp.alignment = Alignment(horizontal="center", vertical="center")
    c_emp_grp.border = cell_border

    col_cursor = 2
    day_column_meta = []
    for blk in week_blocks:
        w_idx = blk["week_number"] - 1
        start_c = col_cursor
        end_c = col_cursor + 6
        ws.merge_cells(start_row=3, start_column=start_c, end_row=3, end_column=end_c)
        w_cell = ws.cell(row=3, column=start_c, value=blk["label"])
        w_cell.font = week_banner_font
        w_cell.fill = week_banner_fills[w_idx % len(week_banner_fills)]
        w_cell.alignment = Alignment(horizontal="center", vertical="center")
        for c_i in range(start_c, end_c + 1):
            ws.cell(row=3, column=c_i).border = cell_border
            ws.cell(row=3, column=c_i).fill = week_banner_fills[w_idx % len(week_banner_fills)]

        for d in blk["days"]:
            day_column_meta.append(
                {
                    "col": col_cursor,
                    "week_start": blk["week_start"],
                    "date": d,
                    "day_idx": d.weekday(),
                    "day_name": DAY_LABELS[d.weekday()],
                    "is_past": d < today,
                    "header_fill": day_header_fills[w_idx % len(day_header_fills)],
                }
            )
            col_cursor += 1
    ws.row_dimensions[3].height = 22

    c_emp_hdr = ws.cell(row=4, column=1, value="Çalışan Adı Soyadı")
    c_emp_hdr.font = header_font
    c_emp_hdr.fill = emp_header_fill
    c_emp_hdr.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    c_emp_hdr.border = header_border

    for meta in day_column_meta:
        hdr_text = f"{meta['day_name']}\n{meta['date'].strftime('%d.%m.%Y')}"
        cell = ws.cell(row=4, column=meta["col"], value=hdr_text)
        cell.font = header_font
        cell.fill = meta["header_fill"]
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = header_border
    ws.row_dimensions[4].height = 30

    current_row = 5
    for idx, emp in enumerate(employees):
        emp_cell = ws.cell(row=current_row, column=1, value=display_name(emp))
        emp_cell.font = emp_font
        emp_cell.fill = emp_col_fill if idx % 2 == 0 else zebra_fill
        emp_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        emp_cell.border = cell_border

        for meta in day_column_meta:
            sh = plan_map.get((meta["week_start"], emp.id, meta["day_idx"]))
            cell = ws.cell(row=current_row, column=meta["col"])
            cell.border = cell_border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

            if sh:
                is_leave = sh.name.strip().casefold() == "izinli"
                cell.value = f"{sh.name}\n({sh.start_time:%H:%M} - {sh.end_time:%H:%M})"
                if is_leave:
                    cell.font = leave_font
                    cell.fill = leave_fill
                elif meta["is_past"]:
                    cell.font = past_font
                    cell.fill = past_fill
                else:
                    cell.font = assigned_font
                    cell.fill = assigned_fill
            else:
                cell.value = services.DAY_OFF_LABEL
                cell.font = past_font if meta["is_past"] else unassigned_font
                cell.fill = past_fill if meta["is_past"] else (zebra_fill if idx % 2 == 1 else unassigned_fill)

        ws.row_dimensions[current_row].height = 28
        current_row += 1

    if not employees:
        ws.merge_cells(start_row=5, start_column=1, end_row=5, end_column=total_cols)
        empty_cell = ws.cell(row=5, column=1, value="Aktif çalışan kaydı bulunamadı.")
        empty_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[5].height = 24

    ws.column_dimensions["A"].width = 26
    for c_i in range(2, total_cols + 1):
        ws.column_dimensions[get_column_letter(c_i)].width = 18

    ws.freeze_panes = "B5"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{file_name}"'
    wb.save(response)
    return response


def _resolve_month_and_selected_employees(request):
    today = timezone.localdate()
    all_active = list(active_employees())
    available_months = get_available_summary_months(today, all_active)

    requested_month_key = (request.GET.get("ay") or "").strip()
    selected_month = next((m for m in available_months if m["key"] == requested_month_key), None)
    if not selected_month and available_months:
        selected_month = available_months[-1]

    if not selected_month:
        messages.error(request, "Özet alınabilecek ay bulunamadı.")
        return None, None, redirect(_plan_url(_int_or_none(request.GET.get("hafta")) or 1))

    selected_ids = []
    for raw in request.GET.getlist("emp"):
        val = _int_or_none(raw)
        if val is not None:
            selected_ids.append(val)

    selected_set = set(selected_ids)
    employees = [emp for emp in all_active if emp.id in selected_set] if selected_ids else []
    if not employees:
        messages.error(request, "Excel'e aktarmak için en az bir çalışan seçin.")
        return None, None, redirect(_plan_url(_int_or_none(request.GET.get("hafta")) or 1, month_key=selected_month["key"]))

    return selected_month, employees, None


@staff_required
def export_monthly_summary_excel(request):
    selected_month, employees, err_response = _resolve_month_and_selected_employees(request)
    if err_response:
        return err_response

    start_d = selected_month["start_date"]
    end_d = selected_month["end_date"]
    total_days_in_month = (end_d - start_d).days + 1
    week_starts = sorted({monday_of(start_d + timedelta(days=i)) for i in range(total_days_in_month)})

    plans = WeeklyShiftPlan.objects.filter(
        week_start__in=week_starts,
        user__in=employees,
    ).select_related("shift")

    by_user_date = {}
    for p in plans:
        actual_d = p.week_start + timedelta(days=p.day_of_week)
        if start_d <= actual_d <= end_d:
            by_user_date.setdefault(p.user_id, {})[actual_d] = p.shift

    workplace = get_workplace()
    month_title_tr = f"{MONTH_NAMES_TR[selected_month['month']]} {selected_month['year']}"
    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plan Ozeti"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_navy = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_border = Border(left=thin_side, right=thin_side, top=med_navy, bottom=med_navy)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    subtitle_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    emp_col_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    info_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="334155")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    emp_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    body_font = Font(name="Calibri", size=10, bold=False, color="0F172A")
    muted_font = Font(name="Calibri", size=10, color="64748B")
    ok_font = Font(name="Calibri", size=10, bold=True, color="166534")
    info_font = Font(name="Calibri", size=10, bold=True, color="1E40AF")

    headers = [
        "Çalışan Adı Soyadı",
        "Ay / Dönem",
        "Ay Günü",
        "Vardiya günü",
        "İzin günü",
        "Toplam süre",
    ]
    total_cols = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    c_title = ws.cell(row=1, column=1, value=f"{workplace.name} — {month_title_tr} Plan Özeti")
    c_title.font = title_font
    c_title.fill = title_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    c_sub = ws.cell(
        row=2,
        column=1,
        value=f"Dönem: {start_d:%d.%m.%Y} - {end_d:%d.%m.%Y} (1–{end_d.day})   |   Seçili Personel: {len(employees)}   |   Rapor Tarihi: {now_str}",
    )
    c_sub.font = subtitle_font
    c_sub.fill = subtitle_fill
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    ws.row_dimensions[3].height = 24
    for c_idx, h_text in enumerate(headers, start=1):
        h_cell = ws.cell(row=3, column=c_idx, value=h_text)
        h_cell.font = header_font
        h_cell.fill = header_fill
        h_cell.border = header_border
        h_cell.alignment = Alignment(
            horizontal="left" if c_idx == 1 else "center",
            vertical="center",
            indent=1 if c_idx == 1 else 0,
        )

    current_row = 4
    for idx, emp in enumerate(employees):
        user_map = by_user_date.get(emp.id, {})
        shift_days = 0
        leave_days = 0
        total_minutes = 0
        for day_offset in range(total_days_in_month):
            d = start_d + timedelta(days=day_offset)
            sh = user_map.get(d)
            if sh:
                shift_days += 1
                total_minutes += _shift_duration_minutes(sh)
            else:
                leave_days += 1

        row_vals = [
            display_name(emp),
            month_title_tr,
            f"{total_days_in_month} gün",
            f"{shift_days} gün",
            f"{leave_days} gün",
            _format_duration_hm(total_minutes),
        ]
        row_fill = white_fill if idx % 2 == 0 else zebra_fill
        ws.row_dimensions[current_row].height = 22

        for c_idx, val in enumerate(row_vals, start=1):
            cell = ws.cell(row=current_row, column=c_idx, value=val)
            cell.border = cell_border
            cell.fill = emp_col_fill if c_idx == 1 else row_fill
            cell.font = emp_font if c_idx == 1 else body_font
            cell.alignment = Alignment(
                horizontal="left" if c_idx == 1 else "center",
                vertical="center",
                indent=1 if c_idx == 1 else 0,
            )

            if c_idx == 4 and shift_days > 0:
                cell.font = info_font
                cell.fill = info_fill
            elif c_idx == 5 and leave_days > 0:
                cell.font = muted_font
            elif c_idx == 6:
                cell.font = ok_font
                cell.fill = ok_fill

        current_row += 1

    col_widths = {1: 28, 2: 20, 3: 14, 4: 16, 5: 16, 6: 20}
    for c_idx, width in col_widths.items():
        ws.column_dimensions[get_column_letter(c_idx)].width = width

    ws.freeze_panes = "A4"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="aylik_plan_ozeti_{selected_month["key"]}.xlsx"'
    wb.save(response)
    return response


@staff_required
def export_monthly_actual_summary_excel(request):
    selected_month, employees, err_response = _resolve_month_and_selected_employees(request)
    if err_response:
        return err_response

    start_d = selected_month["start_date"]
    end_d = selected_month["end_date"]
    summary_rows = build_actual_log_summary(selected_month["year"], selected_month["month"], employees)

    workplace = get_workplace()
    month_title_tr = f"{MONTH_NAMES_TR[selected_month['month']]} {selected_month['year']}"
    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Giris Cikis Ozeti"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_navy = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_border = Border(left=thin_side, right=thin_side, top=med_navy, bottom=med_navy)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    subtitle_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    emp_col_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    info_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="334155")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    emp_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    body_font = Font(name="Calibri", size=10, bold=False, color="0F172A")
    muted_font = Font(name="Calibri", size=10, color="64748B")
    ok_font = Font(name="Calibri", size=10, bold=True, color="166534")
    info_font = Font(name="Calibri", size=10, bold=True, color="1E40AF")
    warn_font = Font(name="Calibri", size=10, bold=True, color="B45309")

    headers = [
        "Çalışan Adı Soyadı",
        "Ay / Dönem",
        "Kayıt Sayısı",
        "Vardiya Bazlı Kalış Süresi",
        "Toplam Dakika",
        "Toplam Süre (sa:dk)",
        "Açık Kayıt",
    ]
    total_cols = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    c_title = ws.cell(row=1, column=1, value=f"{workplace.name} — {month_title_tr} Giriş-Çıkış Bazlı Özet")
    c_title.font = title_font
    c_title.fill = title_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    c_sub = ws.cell(
        row=2,
        column=1,
        value=f"Dönem: {start_d:%d.%m.%Y} - {end_d:%d.%m.%Y}   |   Seçili Personel: {len(employees)}   |   Rapor Tarihi: {now_str}",
    )
    c_sub.font = subtitle_font
    c_sub.fill = subtitle_fill
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20

    ws.row_dimensions[3].height = 24
    for c_idx, h_text in enumerate(headers, start=1):
        h_cell = ws.cell(row=3, column=c_idx, value=h_text)
        h_cell.font = header_font
        h_cell.fill = header_fill
        h_cell.border = header_border
        h_cell.alignment = Alignment(
            horizontal="left" if c_idx in (1, 4) else "center",
            vertical="center",
            indent=1 if c_idx in (1, 4) else 0,
        )

    current_row = 4
    for idx, row in enumerate(summary_rows):
        row_vals = [
            row["employee"],
            month_title_tr,
            row["log_count"],
            row["breakdown_text"],
            f"{row['total_minutes']} dk",
            row["total_duration"],
            row["open_count"],
        ]
        row_fill = white_fill if idx % 2 == 0 else zebra_fill
        ws.row_dimensions[current_row].height = 24

        for c_idx, val in enumerate(row_vals, start=1):
            cell = ws.cell(row=current_row, column=c_idx, value=val)
            cell.border = cell_border
            cell.fill = emp_col_fill if c_idx == 1 else row_fill
            cell.font = emp_font if c_idx == 1 else body_font
            cell.alignment = Alignment(
                horizontal="left" if c_idx in (1, 4) else "center",
                vertical="center",
                indent=1 if c_idx in (1, 4) else 0,
                wrap_text=(c_idx == 4),
            )

            if c_idx == 3 and row["log_count"] > 0:
                cell.font = info_font
                cell.fill = info_fill
            elif c_idx == 4 and row["breakdown_text"] == "-":
                cell.font = muted_font
            elif c_idx in (5, 6):
                cell.font = ok_font
                cell.fill = ok_fill
            elif c_idx == 7 and row["open_count"] > 0:
                cell.font = warn_font
                cell.fill = warn_fill

        current_row += 1

    col_widths = {1: 28, 2: 20, 3: 14, 4: 44, 5: 16, 6: 20, 7: 14}
    for c_idx, width in col_widths.items():
        ws.column_dimensions[get_column_letter(c_idx)].width = width

    ws.freeze_panes = "A4"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="aylik_giris_cikis_ozeti_{selected_month["key"]}.xlsx"'
    wb.save(response)
    return response


@staff_required
def history_view(request):
    form = HistoryFilterForm.for_request(request.GET)
    logs, totals = [], []
    if form.is_valid():
        logs, totals = services.attendance_history(
            form.cleaned_data["start"], form.cleaned_data["end"], form.cleaned_data["employee"]
        )

    today = timezone.localdate()
    employees = list(active_employees())
    summary_months = get_available_summary_months(today, employees)
    requested_month_key = (request.GET.get("ay") or "").strip()
    selected_month = next((m for m in summary_months if m["key"] == requested_month_key), None)
    if not selected_month and summary_months:
        selected_month = summary_months[-1]

    monthly_summary = (
        build_month_summary(selected_month["year"], selected_month["month"], employees)
        if selected_month
        else []
    )

    return render(
        request,
        "attendance/history.html",
        {
            "form": form,
            "logs": logs,
            "totals": totals,
            "query": request.GET.urlencode(),
            "summary_months": summary_months,
            "selected_month": selected_month,
            "monthly_summary": monthly_summary,
        },
    )


@staff_required
def history_export_excel(request):
    form = HistoryFilterForm.for_request(request.GET)
    if not form.is_valid():
        messages.error(request, first_error(form))
        return redirect("history")
    start, end = form.cleaned_data["start"], form.cleaned_data["end"]
    selected_emp = form.cleaned_data["employee"]
    logs, totals = services.attendance_history(start, end, selected_emp)

    workplace = get_workplace()
    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")
    period_str = f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
    emp_label = display_name(selected_emp) if selected_emp else "Tüm Çalışanlar"

    thin_side = Side(border_style="thin", color="CBD5E1")
    med_navy = Side(border_style="medium", color="0F172A")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_border = Border(left=thin_side, right=thin_side, top=med_navy, bottom=med_navy)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    subtitle_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    zebra_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")

    ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    alert_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    info_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="334155")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, bold=False, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    ok_font = Font(name="Calibri", size=10, bold=True, color="166534")
    warn_font = Font(name="Calibri", size=10, bold=True, color="B45309")
    alert_font = Font(name="Calibri", size=10, bold=True, color="991B1B")
    info_font = Font(name="Calibri", size=10, bold=True, color="1E40AF")

    def style_sheet_banner(sheet, title_text, subtitle_text, col_count):
        sheet.views.sheetView[0].showGridLines = True
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=col_count)
        t_cell = sheet.cell(row=1, column=1, value=title_text)
        t_cell.font = title_font
        t_cell.fill = title_fill
        t_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        sheet.row_dimensions[1].height = 28

        sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=col_count)
        s_cell = sheet.cell(row=2, column=1, value=subtitle_text)
        s_cell.font = subtitle_font
        s_cell.fill = subtitle_fill
        s_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        sheet.row_dimensions[2].height = 20

        sheet.freeze_panes = "A4"
        sheet.page_setup.orientation = sheet.ORIENTATION_LANDSCAPE
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4

    wb = openpyxl.Workbook()

    ws = wb.active
    ws.title = "Kayitlar"
    log_headers = ["Tarih", "Çalışan", "Giriş", "Çıkış", "Süre (sa:dk)", "Gecikme (dk)", "Kaynak"]
    style_sheet_banner(
        ws,
        f"{workplace.name} — Mesai Geçmişi Kayıtları",
        f"Dönem: {period_str}   |   Personel: {emp_label}   |   Rapor Tarihi: {now_str}",
        len(log_headers),
    )

    ws.row_dimensions[3].height = 24
    for c_idx, h_text in enumerate(log_headers, start=1):
        h_cell = ws.cell(row=3, column=c_idx, value=h_text)
        h_cell.font = header_font
        h_cell.fill = header_fill
        h_cell.border = header_border
        h_cell.alignment = Alignment(
            horizontal="left" if c_idx == 2 else "center",
            vertical="center",
            indent=1 if c_idx == 2 else 0,
        )

    cur_row = 4
    for idx, log in enumerate(logs):
        row_fill = white_fill if idx % 2 == 0 else zebra_fill
        has_checkout = bool(log.check_out_at)
        late_mins = log.late_minutes or 0
        values = [
            log.work_date.strftime("%d.%m.%Y"),
            display_name(log.user),
            timezone.localtime(log.check_in_at).strftime("%H:%M"),
            timezone.localtime(log.check_out_at).strftime("%d.%m %H:%M") if has_checkout else "Çıkış yok",
            services.format_minutes(log.worked_minutes) if log.worked_minutes is not None else "-",
            late_mins,
            log.get_source_display(),
        ]
        ws.row_dimensions[cur_row].height = 22
        for c_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=val)
            cell.border = cell_border
            cell.fill = row_fill
            cell.font = body_font
            cell.alignment = Alignment(
                horizontal="left" if c_idx == 2 else "center",
                vertical="center",
                indent=1 if c_idx == 2 else 0,
            )

            if c_idx == 4 and not has_checkout:
                cell.font = alert_font
                cell.fill = alert_fill
            elif c_idx == 6 and late_mins > 0:
                cell.font = warn_font
                cell.fill = warn_fill
            elif c_idx == 7 and log.source == services.SOURCE_MANUAL:
                cell.font = info_font
                cell.fill = info_fill

        cur_row += 1

    if not logs:
        ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=len(log_headers))
        empty_cell = ws.cell(row=4, column=1, value="Seçilen filtreye uygun kayıt bulunamadı.")
        empty_cell.font = subtitle_font
        empty_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[4].height = 24

    log_widths = {1: 14, 2: 26, 3: 11, 4: 16, 5: 15, 6: 16, 7: 16}
    for c_idx, width in log_widths.items():
        ws.column_dimensions[get_column_letter(c_idx)].width = width

    summary = wb.create_sheet("Toplamlar")
    sum_headers = ["Çalışan", "Gün", "Toplam süre (sa:dk)", "Geç kalma sayısı", "Çıkışsız kayıt"]
    style_sheet_banner(
        summary,
        f"{workplace.name} — Çalışan Mesai Toplamları",
        f"Dönem: {period_str}   |   Personel: {emp_label}   |   Rapor Tarihi: {now_str}",
        len(sum_headers),
    )

    summary.row_dimensions[3].height = 24
    for c_idx, h_text in enumerate(sum_headers, start=1):
        h_cell = summary.cell(row=3, column=c_idx, value=h_text)
        h_cell.font = header_font
        h_cell.fill = header_fill
        h_cell.border = header_border
        h_cell.alignment = Alignment(
            horizontal="left" if c_idx == 1 else "center",
            vertical="center",
            indent=1 if c_idx == 1 else 0,
        )

    s_row = 4
    for idx, row in enumerate(totals):
        row_fill = white_fill if idx % 2 == 0 else zebra_fill
        late_cnt = row["late_count"] or 0
        missing_cnt = row["missing_out"] or 0
        vals = [row["name"], row["days"], row["worked"], late_cnt, missing_cnt]
        summary.row_dimensions[s_row].height = 22
        for c_idx, val in enumerate(vals, start=1):
            cell = summary.cell(row=s_row, column=c_idx, value=val)
            cell.border = cell_border
            cell.fill = row_fill
            cell.font = bold_font if c_idx in (1, 3) else body_font
            cell.alignment = Alignment(
                horizontal="left" if c_idx == 1 else "center",
                vertical="center",
                indent=1 if c_idx == 1 else 0,
            )

            if c_idx == 4:
                if late_cnt > 0:
                    cell.font = warn_font
                    cell.fill = warn_fill
                else:
                    cell.font = ok_font
                    cell.fill = ok_fill
            elif c_idx == 5 and missing_cnt > 0:
                cell.font = alert_font
                cell.fill = alert_fill

        s_row += 1

    if not totals:
        summary.merge_cells(start_row=4, start_column=1, end_row=4, end_column=len(sum_headers))
        s_empty = summary.cell(row=4, column=1, value="Seçilen filtreye uygun özet verisi bulunamadı.")
        s_empty.font = subtitle_font
        s_empty.alignment = Alignment(horizontal="center", vertical="center")
        summary.row_dimensions[4].height = 24

    sum_widths = {1: 28, 2: 12, 3: 22, 4: 20, 5: 18}
    for c_idx, width in sum_widths.items():
        summary.column_dimensions[get_column_letter(c_idx)].width = width

    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="mesai_gecmisi_{start}_{end}.xlsx"'
    wb.save(response)
    return response


@staff_api_required
def latest_notifications_api(request):
    now = timezone.now()
    try:
        services.dispatch_missing_checkout_reminders(now)
    except Exception as exc:
        logger.warning("Eksik çıkış hatırlatma hatası (latest_notifications_api): %s", exc)
    try:
        services.dispatch_shift_start_reminders(now, lead_minutes=30)
    except Exception as exc:
        logger.warning("Vardiya başlangıç hatırlatma hatası (latest_notifications_api): %s", exc)
    try:
        services.dispatch_shift_end_reminders(now, lead_minutes=30)
    except Exception as exc:
        logger.warning("Vardiya bitiş hatırlatma hatası (latest_notifications_api): %s", exc)
    try:
        services.dispatch_no_show_alerts(now)
    except Exception as exc:
        logger.warning("Vardiyada değil uyarı hatası (latest_notifications_api): %s", exc)
    try:
        services.dispatch_unplanned_shift_alerts(now, lookahead_days=2)
    except Exception as exc:
        logger.warning("Planlanmamış vardiya uyarı hatası (latest_notifications_api): %s", exc)
    context = {"activity": services.activity_events(), **_today_logs_context(timezone.localdate(now))}
    return JsonResponse(
        {
            "stamp": services.activity_stamp(),
            "activity_html": render_to_string("attendance/_activity.html", context, request=request),
            "today_html": render_to_string("attendance/_today_logs.html", context, request=request),
        }
    )


@staff_required
def checklist_manage(request):
    shifts = list(Shift.objects.order_by("start_time", "name"))
    shift_ids = {str(sh.id) for sh in shifts}
    raw_filter = (request.GET.get("vardiya") or "").strip()
    selected_shift_filter = raw_filter if (raw_filter == "genel" or raw_filter in shift_ids) else ""

    editing_item = None
    edit_id = request.GET.get("duzenle")
    if edit_id:
        editing_item = ChecklistTemplateItem.objects.filter(pk=edit_id).first()

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()

        if action == "create_item":
            post_data = request.POST.copy()
            if not (post_data.get("sort_order") or "").strip():
                post_data["sort_order"] = "10"
            form = ChecklistTemplateItemForm(post_data)
            if form.is_valid():
                item = form.save(commit=False)
                item.is_active = True
                item.save()
                messages.success(request, "Kontrol listesi maddesi eklendi.")
            else:
                messages.error(request, first_error(form) or "Madde eklenemedi.")
            return redirect("checklist_manage")

        if action == "update_item":
            item_id = request.POST.get("item_id")
            obj = ChecklistTemplateItem.objects.filter(pk=item_id).first()
            if not obj:
                messages.error(request, "Düzenlenecek madde bulunamadı.")
                return redirect("checklist_manage")

            post_data = request.POST.copy()
            if not (post_data.get("sort_order") or "").strip():
                post_data["sort_order"] = str(obj.sort_order or 10)
            form = ChecklistTemplateItemForm(post_data, instance=obj)
            if form.is_valid():
                form.save()
                messages.success(request, "Madde güncellendi.")
            else:
                messages.error(request, first_error(form) or "Madde güncellenemedi.")
            return redirect("checklist_manage")

        if action == "delete_item":
            item_id = request.POST.get("item_id")
            deleted, _ = ChecklistTemplateItem.objects.filter(pk=item_id).delete()
            if deleted:
                messages.success(request, "Madde silindi.")
            else:
                messages.error(request, "Silinecek madde bulunamadı.")
            return redirect("checklist_manage")

    edit_form = ChecklistTemplateItemForm(instance=editing_item) if editing_item else None
    create_form = ChecklistTemplateItemForm()

    items_qs = ChecklistTemplateItem.objects.select_related("shift")
    if selected_shift_filter == "genel":
        items_qs = items_qs.filter(shift__isnull=True)
    elif selected_shift_filter:
        items_qs = items_qs.filter(Q(shift_id=int(selected_shift_filter)) | Q(shift__isnull=True))

    checklist_items = list(items_qs.order_by("stage", "sort_order", "id"))

    all_checklist_records = list(
        ShiftChecklistRecord.objects.select_related("completed_by", "attendance_log__shift")
        .order_by("-completed_at")
    )

    return render(
        request,
        "attendance/checklist.html",
        {
            "shifts": shifts,
            "checklist_items": checklist_items,
            "all_checklist_records": all_checklist_records,
            "editing_item": editing_item,
            "edit_form": edit_form,
            "create_form": create_form,
            "selected_shift_filter": selected_shift_filter,
        },
    )