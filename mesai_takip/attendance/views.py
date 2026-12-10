import json
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.contrib.messages.views import SuccessMessageMixin
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import services
from .device_lock import reset_user_device_lock, verify_or_bind_device
from .forms import (
    EmployeeCreateForm,
    HistoryFilterForm,
    LoginForm,
    ManualCheckInForm,
    ManualCheckOutForm,
    RemoveLogForm,
    ShiftForm,
    active_employees,
    first_error,
)
from .models import AttendanceLog, EmployeeDeviceLock, PushSubscription, Shift, WeeklyShiftPlan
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
SCREEN_SESSION_SECONDS = 365 * 24 * 60 * 60

SERVICE_WORKER_JS = """self.addEventListener("push", (event) => {
  let payload = {
    title: "Mesai Takip Bildirimi",
    body: "Yeni giriş/çıkış hareketi kaydedildi.",
    url: "/"
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      payload = { ...payload, ...parsed };
    } catch (e) {
      payload.body = event.data.text() || payload.body;
    }
  }

  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      data: { url: payload.url },
      tag: "panama-shift-alert",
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
          client.navigate(targetUrl);
          return client.focus();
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


class PanamaLoginView(LoginView):
    template_name = "attendance/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        user = self.request.user

        allowed, error_msg = verify_or_bind_device(user, self.request)
        if not allowed:
            logout(self.request)
            messages.error(self.request, error_msg)
            return redirect("login")

        if is_screen_account(user):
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
    return render(request, "attendance/scan.html", {"action": action, "log": log})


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
    try:
        action, _, message = services.scan_attendance(
            request.user,
            qr_token=qr_token,
            latitude=parse_number(data.get("latitude"), -90, 90),
            longitude=parse_number(data.get("longitude"), -180, 180),
            accuracy=parse_number(data.get("accuracy"), 0, 10_000_000),
        )
    except AttendanceError as exc:
        return JsonResponse({"ok": False, "error": exc.message}, status=400)
    return JsonResponse({"ok": True, "action": action, "message": message})


@staff_api_required
@require_POST
def push_subscribe_api(request):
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


@employee_required
def profile_view(request):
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

    recent_logs = AttendanceLog.objects.filter(user=request.user).select_related("shift")[:10]
    return render(
        request,
        "attendance/profile.html",
        {
            "status": services.employee_status(request.user),
            "missing": services.missing_checkouts(request.user),
            "monday": monday,
            "rows": rows,
            "recent_logs": recent_logs,
            "day_labels": ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"],
            "team_plan": services.team_week_plan(monday),
        },
    )


@staff_required
def employees_manage_view(request):
    form = EmployeeCreateForm()

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create_employee":
            form = EmployeeCreateForm(request.POST)
            if form.is_valid():
                user = form.save()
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


@staff_required
def dashboard_view(request):
    today = timezone.localdate()
    today_ctx = _today_logs_context(today)
    open_logs = _with_state(
        AttendanceLog.objects.filter(check_out_at__isnull=True).select_related("user", "shift").order_by("check_in_at")
    )

    week_blocks = get_four_full_weeks(today)
    four_week_team_plans = [
        {
            "week_number": blk["week_number"],
            "week_start": blk["week_start"],
            "label": f"{blk['week_number']}. Hafta ({blk['days'][0]:%d.%m} - {blk['days'][-1]:%d.%m})",
            "team_plan": services.team_week_plan(blk["week_start"]),
        }
        for blk in week_blocks
    ]

    return render(
        request,
        "attendance/dashboard.html",
        {
            "today": today,
            **today_ctx,
            "open_logs": [log for log in open_logs if log.work_date < today],
            "counts": {
                "in": sum(1 for log in open_logs if log.state == services.STATE_IN),
                "late": sum(1 for log in today_ctx["logs"] if log.status == "late"),
                "missing": sum(1 for log in open_logs if log.state == services.STATE_MISSING_OUT),
            },
            "shifts": Shift.objects.all(),
            "employees": active_employees(),
            "activity": services.activity_events(),
            "activity_stamp": services.activity_stamp(),
            "unplanned_days": services.unplanned_days(today),
            "VAPID_PUBLIC_KEY": getattr(settings, "VAPID_PUBLIC_KEY", ""),
            "day_labels": ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"],
            "four_week_team_plans": four_week_team_plans,
        },
    )


def _selected_week(value, blocks):
    number = _int_or_none(value)
    return number if number in range(1, len(blocks) + 1) else 1


def _plan_url(number):
    return f"{reverse('dashboard_plan')}?hafta={number}"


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
                }
                for emp in employees
            ],
        }
        for d in week["days"]
    ]
    return render(
        request,
        "attendance/plan.html",
        {
            "blocks": blocks,
            "week": week,
            "number": number,
            "days": days,
            "shifts": Shift.objects.all(),
            "employees": employees,
            "unplanned_days": services.unplanned_days(today),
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
        },
    )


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

    with transaction.atomic():
        for blk in blocks:
            save_week_days(blk["week_start"], blk["days"], employees, request.POST, today, valid_shift_ids)
    messages.success(request, success)
    return redirect(target)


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
def export_weekly_plan_excel(request):
    workplace = get_workplace()
    today = timezone.localdate()
    week_blocks = get_four_full_weeks(today)
    week_starts = [blk["week_start"] for blk in week_blocks]

    employees = list(active_employees())
    plans = WeeklyShiftPlan.objects.filter(
        week_start__in=week_starts,
        user__in=employees,
    ).select_related("shift")
    plan_map = {(p.week_start, p.user_id, p.day_of_week): p.shift for p in plans}

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "4 Haftalik Vardiya"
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
    c_title = ws.cell(row=1, column=1, value=f"{workplace.name} — 4 Haftalık Vardiya Planı")
    c_title.font = title_font
    c_title.fill = title_fill
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    period_start = week_blocks[0]["days"][0].strftime("%d.%m.%Y")
    period_end = week_blocks[-1]["days"][-1].strftime("%d.%m.%Y")
    now_str = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    c_sub = ws.cell(
        row=2,
        column=1,
        value=f"Dönem: {period_start} - {period_end} (Pazartesi–Pazar, 4 Hafta)   |   Rapor Tarihi: {now_str}",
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
    for w_idx, blk in enumerate(week_blocks):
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
    response["Content-Disposition"] = f'attachment; filename="4_haftalik_vardiya_plani_{today}.xlsx"'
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
    return render(
        request,
        "attendance/history.html",
        {"form": form, "logs": logs, "totals": totals, "query": request.GET.urlencode()},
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
    context = {"activity": services.activity_events(), **_today_logs_context(timezone.localdate())}
    return JsonResponse(
        {
            "stamp": services.activity_stamp(),
            "activity_html": render_to_string("attendance/_activity.html", context, request=request),
            "today_html": render_to_string("attendance/_today_logs.html", context, request=request),
        }
    )