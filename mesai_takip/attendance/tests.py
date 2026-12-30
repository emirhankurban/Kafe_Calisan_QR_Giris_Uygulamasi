import json
from datetime import date, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from .models import (
    AttendanceLog,
    EmployeeCompensation,
    PayrollAdjustment,
    Shift,
    ShiftPreference,
    ShiftSwapRequest,
    WeeklyShiftPlan,
    WorkplaceSetting,
)
from . import qr_utils

User = get_user_model()
IST = ZoneInfo("Europe/Istanbul")
TODAY = date(2026, 12, 2)
MONDAY = TODAY - timedelta(days=TODAY.weekday())
WORK_LAT, WORK_LON = 37.147152, 29.509694


def at(hour, minute=0, day=TODAY):
    return datetime.combine(day, time(hour, minute), tzinfo=IST)


def frozen(hour, minute=0, day=TODAY):
    return mock.patch("django.utils.timezone.now", return_value=at(hour, minute, day))


class BaseCase(TestCase):
    def setUp(self):
        self.workplace = WorkplaceSetting.objects.create(
            id=1, latitude=WORK_LAT, longitude=WORK_LON, allowed_radius_meters=100
        )
        self.client.defaults["HTTP_X_DEVICE_ID"] = "attendance-test-device-001"
        self.staff = User.objects.create_user("yonetici", password="Yonetici-Sifre-123", is_staff=True)
        self.employee = User.objects.create_user(
            "ayse", password="Calisan-Sifre-123", first_name="Ayşe", last_name="Yılmaz"
        )
        self.morning = Shift.objects.create(
            name="Sabah", start_time=time(9, 0), end_time=time(17, 0), grace_minutes=10
        )

    def plan(self, user, day, shift):
        monday = day - timedelta(days=day.weekday())
        return WeeklyShiftPlan.objects.create(
            week_start=monday, user=user, day_of_week=day.weekday(), shift=shift
        )

    def valid_qr(self):
        return qr_utils.generate_qr_payload(self.workplace.id)


class QrPayloadTests(BaseCase):
    def test_fresh_payload_is_valid(self):
        payload = self.valid_qr()
        self.assertTrue(qr_utils.verify_qr_payload(payload, self.workplace.id))

    def test_previous_slot_is_still_valid(self):
        slot = qr_utils.get_time_slot(-1)
        payload = qr_utils.generate_qr_payload(self.workplace.id, slot)
        self.assertTrue(qr_utils.verify_qr_payload(payload, self.workplace.id))

    def test_older_slot_is_rejected(self):
        slot = qr_utils.get_time_slot(-2)
        payload = qr_utils.generate_qr_payload(self.workplace.id, slot)
        self.assertFalse(qr_utils.verify_qr_payload(payload, self.workplace.id))

    def test_tampered_signature_is_rejected(self):
        payload = self.valid_qr()
        tampered = payload[:-1] + ("0" if payload[-1] != "0" else "1")
        self.assertFalse(qr_utils.verify_qr_payload(tampered, self.workplace.id))

    def test_signature_depends_on_secret_key(self):
        payload = self.valid_qr()
        with self.settings(SECRET_KEY="baska-bir-anahtar"):
            self.assertFalse(qr_utils.verify_qr_payload(payload, self.workplace.id))

    def test_wrong_workplace_and_garbage_are_rejected(self):
        payload = self.valid_qr()
        self.assertFalse(qr_utils.verify_qr_payload(payload, 999))
        for garbage in ["", "WP|x|y|z", "abc", None]:
            self.assertFalse(qr_utils.verify_qr_payload(garbage, self.workplace.id))


class CheckInTests(BaseCase):
    url = reverse("check_in_api")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.employee)
        self.plan(self.employee, TODAY, self.morning)

    def post(self, **overrides):
        body = {"qr_token": self.valid_qr(), "latitude": WORK_LAT, "longitude": WORK_LON, "accuracy": 20}
        body.update(overrides)
        return self.client.post(self.url, data=json.dumps(body), content_type="application/json")

    def test_on_time_check_in(self):
        with frozen(8, 55):
            response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        log = AttendanceLog.objects.get(user=self.employee)
        self.assertEqual(log.work_date, TODAY)
        self.assertEqual(log.status, "on_time")
        self.assertEqual(log.shift, self.morning)

    def test_within_grace_is_on_time(self):
        with frozen(9, 10):
            self.post()
        self.assertEqual(AttendanceLog.objects.get(user=self.employee).status, "on_time")

    def test_late_check_in_counts_minutes_from_shift_start(self):
        with frozen(9, 30):
            self.post()
        log = AttendanceLog.objects.get(user=self.employee)
        self.assertEqual(log.status, "late")
        self.assertEqual(log.late_minutes, 30)

    def test_invalid_qr_is_rejected(self):
        with frozen(8, 55):
            response = self.post(qr_token="WP|1|1|deadbeefdeadbeef")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AttendanceLog.objects.exists())

    def test_far_location_is_rejected(self):
        with frozen(8, 55):
            response = self.post(latitude=WORK_LAT + 0.01)
        self.assertEqual(response.status_code, 400)
        self.assertIn("İş yeri dışındasınız", response.json()["error"])
        self.assertFalse(AttendanceLog.objects.exists())

    def test_location_uncertainty_counts_in_the_employees_favour(self):
        with frozen(8, 55):
            response = self.post(latitude=WORK_LAT + 0.00108, accuracy=40)
        self.assertEqual(response.status_code, 200, response.content)

    def test_outside_even_with_uncertainty_is_rejected(self):
        with frozen(8, 55):
            response = self.post(latitude=WORK_LAT + 0.00135, accuracy=20)
        self.assertEqual(response.status_code, 400)
        self.assertIn("İş yeri dışındasınız", response.json()["error"])

    def test_very_unclear_or_missing_accuracy_is_rejected(self):
        for accuracy in [1500, None]:
            with frozen(8, 55):
                response = self.post(accuracy=accuracy)
            self.assertEqual(response.status_code, 400, accuracy)
            self.assertIn("Konumunuz net değil", response.json()["error"])
        self.assertFalse(AttendanceLog.objects.exists())

    def test_missing_location_is_rejected(self):
        with frozen(8, 55):
            response = self.post(latitude=None, longitude=None)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AttendanceLog.objects.exists())

    def test_second_scan_checks_out_and_third_is_rejected(self):
        with frozen(8, 55):
            self.post()
        with frozen(17, 5):
            response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["action"], "check_out")
        log = AttendanceLog.objects.get(user=self.employee)
        self.assertEqual(log.check_out_at, at(17, 5))
        self.assertEqual(log.worked_minutes, 8 * 60 + 10)
        with frozen(17, 30):
            response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertIn("tamamlandı", response.json()["error"])
        self.assertEqual(AttendanceLog.objects.filter(user=self.employee).count(), 1)

    def test_rescan_right_after_check_in_is_not_a_check_out(self):
        with frozen(8, 55):
            self.post()
        with frozen(8, 58):
            response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertIn("Az önce giriş yaptınız", response.json()["error"])
        self.assertIsNone(AttendanceLog.objects.get(user=self.employee).check_out_at)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_day_without_shift_is_rejected(self):
        WeeklyShiftPlan.objects.all().delete()
        with frozen(8, 55):
            response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Aktif vardiya bulunamadı.")
        self.assertFalse(AttendanceLog.objects.exists())

    def test_nan_location_cannot_skip_the_radius_check(self):
        body = '{"qr_token": "%s", "latitude": NaN, "longitude": NaN}' % self.valid_qr()
        with frozen(8, 55):
            response = self.client.post(self.url, data=body, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AttendanceLog.objects.exists())

    def test_non_numeric_or_out_of_range_location_is_rejected(self):
        for lat, lon in [("abc", WORK_LON), (91, WORK_LON), (WORK_LAT, 181), (True, WORK_LON), ([1], WORK_LON)]:
            with frozen(8, 55):
                response = self.post(latitude=lat, longitude=lon)
            self.assertEqual(response.status_code, 400, (lat, lon))
        self.assertFalse(AttendanceLog.objects.exists())

    def test_body_that_is_not_an_object_is_rejected(self):
        for body in ["[1, 2]", '"metin"', "bozuk{"]:
            response = self.client.post(self.url, data=body, content_type="application/json")
            self.assertEqual(response.status_code, 400, body)

    def test_camera_box_is_not_hidden_when_the_scanner_measures_it(self):
        from django.contrib.staticfiles import finders

        css = open(finders.find("attendance/app.css"), encoding="utf-8").read()
        self.assertNotIn(".page > :empty", css)
        self.assertIn("[hidden] { display: none !important; }", css)
        with frozen(8, 0):
            html = self.client.get(reverse("scan_page")).content.decode()
        self.assertIn('id="camera" class="camera" hidden', html)
        self.assertIn("cameraEl.hidden = false;", html)
        self.assertLess(html.index("cameraEl.hidden = false;"), html.index("await scanner.start("))
        self.assertIn("qrbox: guideBox", html)
        self.assertIn("beyaz çerçevenin içine getirin", html)

    def test_scan_page_loads_qr_library_locally(self):
        with frozen(8, 0):
            response = self.client.get(reverse("scan_page"))
        self.assertContains(response, "/static/attendance/vendor/html5-qrcode-2.3.8.min.js")
        self.assertNotContains(response, "unpkg.com")

    def test_anonymous_api_call_gets_json_401(self):
        self.client.logout()
        response = self.post()
        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.json()["ok"])


class RoleAccessTests(BaseCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import Group

        self.screen = User.objects.create_user("tezgah", password="Ekran-Sifre-2026")
        self.screen.groups.add(Group.objects.get_or_create(name="Ekran")[0])

    def test_employee_cannot_see_qr_or_activity(self):
        self.client.force_login(self.employee)
        self.assertRedirects(self.client.get(reverse("qr_display")), reverse("profile"))
        self.assertEqual(self.client.get(reverse("qr_token_api")).status_code, 403)
        self.assertEqual(self.client.get(reverse("latest_notifications_api")).status_code, 403)

    def test_staff_can_see_qr(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("qr_display")).status_code, 200)
        self.assertEqual(self.client.get(reverse("qr_token_api")).status_code, 200)

    def test_screen_account_sees_only_the_qr(self):
        self.client.force_login(self.screen)
        self.assertEqual(self.client.get(reverse("qr_display")).status_code, 200)
        self.assertEqual(self.client.get(reverse("qr_token_api")).status_code, 200)
        self.assertRedirects(self.client.get(reverse("home")), reverse("qr_display"), fetch_redirect_response=False)
        for name in ["profile", "scan_page", "dashboard", "employees_manage"]:
            self.assertRedirects(self.client.get(reverse(name)), reverse("qr_display"), msg_prefix=name)
        response = self.client.post(reverse("check_in_api"), data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(reverse("latest_notifications_api")).status_code, 403)

    def test_anonymous_api_gets_401(self):
        for name in ["qr_token_api", "latest_notifications_api"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 401, name)


class StaffPageAccessTests(BaseCase):
    staff_pages = ["dashboard", "employees_manage", "export_weekly_plan_excel"]

    def test_anonymous_is_sent_to_login(self):
        for name in self.staff_pages + ["profile", "scan_page"]:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302, name)
            self.assertTrue(response["Location"].startswith(reverse("login") + "?next="), name)

    def test_employee_is_redirected_away(self):
        self.client.force_login(self.employee)
        for name in self.staff_pages:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302, name)
            self.assertEqual(response["Location"], reverse("profile"), name)

    def test_staff_can_open_pages(self):
        self.client.force_login(self.staff)
        with frozen(10, 0):
            for name in self.staff_pages:
                self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_excel_export_is_a_spreadsheet_and_empty_days_say_izinli(self):
        import io
        import openpyxl

        self.plan(self.employee, TODAY, self.morning)
        self.client.force_login(self.staff)
        with frozen(10, 0):
            response = self.client.get(reverse("export_weekly_plan_excel"))
        self.assertIn("spreadsheetml", response["Content-Type"])
        rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.values)
        ayse = next(r for r in rows if r[0] == "Ayşe Yılmaz")
        self.assertIn("Sabah", ayse[TODAY.weekday() + 1])
        self.assertEqual(ayse[TODAY.weekday() + 2], "İzinli")

    def test_dashboard_warns_about_days_nobody_is_planned(self):
        self.client.force_login(self.staff)
        with frozen(10, 0):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "hiç kimseye vardiya atanmamış gün var")
        for offset in range(7):
            self.plan(self.employee, TODAY + timedelta(days=offset), self.morning)
        with frozen(10, 0):
            response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, "hiç kimseye vardiya atanmamış gün var")


class AuthTests(BaseCase):
    login_url = reverse("login")

    def setUp(self):
        super().setUp()
        cache.clear()

    def login(self, username, password, **extra):
        return self.client.post(self.login_url, {"username": username, "password": password, **extra})

    def test_valid_login_goes_home(self):
        response = self.login("ayse", "Calisan-Sifre-123")
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_wrong_password_shows_generic_error(self):
        response = self.login("ayse", "yanlis")
        self.assertContains(response, "Kullanıcı adı veya şifre hatalı.")

    def test_next_to_other_site_is_ignored(self):
        response = self.login("ayse", "Calisan-Sifre-123", next="//kotu-site.example/")
        self.assertEqual(response["Location"], reverse("home"))

    def test_next_inside_site_is_followed(self):
        response = self.login("ayse", "Calisan-Sifre-123", next=reverse("profile"))
        self.assertEqual(response["Location"], reverse("profile"))

    def test_password_is_not_stripped(self):
        User.objects.create_user("bosluk", password="  Bosluklu-Sifre-9  ")
        response = self.login("bosluk", "  Bosluklu-Sifre-9  ")
        self.assertEqual(response.status_code, 302)

    def test_lockout_after_five_failures_even_with_right_password(self):
        for _ in range(5):
            self.login("ayse", "yanlis")
        response = self.login("ayse", "Calisan-Sifre-123")
        self.assertContains(response, "Çok fazla hatalı deneme")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_lockout_also_protects_admin_login(self):
        for _ in range(5):
            self.client.post(reverse("admin:login"), {"username": "yonetici", "password": "yanlis"})
        self.client.post(reverse("admin:login"), {"username": "yonetici", "password": "Yonetici-Sifre-123"})
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_logout_requires_post(self):
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, self.login_url, fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)


class EmployeeCreateTests(BaseCase):
    url = reverse("employees_manage")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def create(self, **data):
        payload = {"action": "create_employee", "full_name": "Mehmet Kaya", "username": "mehmet",
                   "password": "Guclu-Sifre-2026"}
        payload.update(data)
        return self.client.post(self.url, payload)

    def test_valid_employee_is_created(self):
        response = self.create()
        self.assertRedirects(response, self.url)
        user = User.objects.get(username="mehmet")
        self.assertEqual((user.first_name, user.last_name), ("Mehmet", "Kaya"))
        self.assertTrue(user.check_password("Guclu-Sifre-2026"))

    def test_weak_password_is_rejected(self):
        response = self.create(password="1")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="mehmet").exists())

    def test_duplicate_username_is_rejected_case_insensitively(self):
        response = self.create(username="AYSE")
        self.assertContains(response, "zaten kayıtlı")

    def test_employees_cannot_be_deleted_only_deactivated(self):
        AttendanceLog.objects.create(user=self.employee, work_date=TODAY, check_in_at=at(9, 0), status="on_time")
        self.client.post(self.url, {"action": "remove_employee", "user_id": self.employee.id})
        self.assertTrue(User.objects.filter(pk=self.employee.pk).exists())
        self.client.post(self.url, {"action": "toggle_employee", "user_id": self.employee.id})
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)
        self.assertTrue(AttendanceLog.objects.filter(user=self.employee).exists())
        self.assertNotContains(self.client.get(self.url), 'value="remove_employee"')


class PasswordChangeTests(BaseCase):
    url = reverse("password_change")

    def test_employee_changes_own_password(self):
        self.client.force_login(self.employee)
        response = self.client.post(self.url, {
            "old_password": "Calisan-Sifre-123",
            "new_password1": "Yeni-Guclu-Sifre-77",
            "new_password2": "Yeni-Guclu-Sifre-77",
        })
        self.assertEqual(response.status_code, 302)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password("Yeni-Guclu-Sifre-77"))

    def test_weak_new_password_is_rejected(self):
        self.client.force_login(self.employee)
        self.client.post(self.url, {"old_password": "Calisan-Sifre-123",
                                    "new_password1": "12345", "new_password2": "12345"})
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password("Calisan-Sifre-123"))

    def test_profile_links_to_password_change_and_anonymous_is_sent_to_login(self):
        self.assertTrue(self.client.get(self.url)["Location"].startswith(reverse("login")))
        self.client.force_login(self.employee)
        with frozen(10, 0):
            self.assertContains(self.client.get(reverse("profile")), self.url)


class RemoveLogWarningTests(BaseCase):
    def test_confirm_text_says_it_is_permanent(self):
        AttendanceLog.objects.create(user=self.employee, work_date=TODAY, check_in_at=at(9, 0), status="on_time")
        self.client.force_login(self.staff)
        with frozen(10, 0):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "kalıcı olarak silinir")


class PlanSaveTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def field(self, day):
        return f"shift_{self.employee.id}_{day.isoformat()}"

    def test_future_days_are_saved_and_past_days_are_kept(self):
        yesterday, tomorrow = TODAY - timedelta(days=1), TODAY + timedelta(days=1)
        old = self.plan(self.employee, yesterday, self.morning)
        with frozen(10, 0):
            self.client.post(
                reverse("dashboard_save_plan"),
                {
                    "action": "save_plan",
                    self.field(yesterday): "",
                    self.field(tomorrow): str(self.morning.id),
                },
            )
        self.assertTrue(WeeklyShiftPlan.objects.filter(pk=old.pk).exists())
        self.assertTrue(
            WeeklyShiftPlan.objects.filter(
                user=self.employee, week_start=MONDAY, day_of_week=tomorrow.weekday()
            ).exists()
        )

    def test_empty_value_removes_a_future_assignment(self):
        tomorrow = TODAY + timedelta(days=1)
        self.plan(self.employee, tomorrow, self.morning)
        with frozen(10, 0):
            self.client.post(reverse("dashboard_save_plan"), {"action": "save_plan", self.field(tomorrow): ""})
        self.assertFalse(
            WeeklyShiftPlan.objects.filter(user=self.employee, day_of_week=tomorrow.weekday()).exists()
        )

    def test_unknown_or_garbage_shift_id_does_not_crash_or_change_the_cell(self):
        tomorrow = TODAY + timedelta(days=1)
        self.plan(self.employee, tomorrow, self.morning)
        for value in ["99999", "abc"]:
            with frozen(10, 0):
                response = self.client.post(
                    reverse("dashboard_save_plan"), {"action": "save_plan", self.field(tomorrow): value}
                )
            self.assertEqual(response.status_code, 302, value)
        self.assertTrue(
            WeeklyShiftPlan.objects.filter(user=self.employee, day_of_week=tomorrow.weekday()).exists()
        )

    def test_single_week_save(self):
        tomorrow = TODAY + timedelta(days=1)
        with frozen(10, 0):
            self.client.post(
                reverse("dashboard_save_plan"),
                {"action": "save_week", "week_start_selected": MONDAY.isoformat(),
                 self.field(tomorrow): str(self.morning.id)},
            )
        self.assertTrue(WeeklyShiftPlan.objects.filter(user=self.employee, week_start=MONDAY).exists())


class DashboardActionTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def messages_of(self, response):
        return [str(m) for m in response.wsgi_request._messages]

    def test_add_shift(self):
        response = self.client.post(
            reverse("dashboard_add_shift"),
            {"name": "Akşam", "start_time": "17:00", "end_time": "23:00", "grace_minutes": "", "hafta": "2"},
        )
        self.assertRedirects(response, reverse("dashboard_plan") + "?hafta=2", fetch_redirect_response=False)
        self.assertEqual(Shift.objects.get(name="Akşam").grace_minutes, 10)

    def test_add_shift_with_bad_input_does_not_crash(self):
        for data in [{"name": "X", "start_time": "25:99", "end_time": "23:00"},
                     {"name": "X", "start_time": "17:00", "end_time": "23:00", "grace_minutes": "abc"},
                     {"name": "X", "start_time": "17:00", "end_time": "23:00", "grace_minutes": "500"}]:
            response = self.client.post(reverse("dashboard_add_shift"), data)
            self.assertEqual(response.status_code, 302, data)
        self.assertFalse(Shift.objects.filter(name="X").exists())

    def test_day_off_cannot_be_added_as_a_shift(self):
        for name in ["İzinli", "izinli", " IZINLI "]:
            self.client.post(reverse("dashboard_add_shift"),
                             {"name": name, "start_time": "00:00", "end_time": "00:00"})
        self.assertFalse(Shift.objects.filter(name__iexact="izinli").exists())
        self.assertFalse(Shift.objects.filter(name="İzinli").exists())

    def test_get_on_action_urls_is_not_allowed(self):
        for name in ["dashboard_add_shift", "dashboard_save_plan", "dashboard_manual_check_in",
                     "dashboard_remove_log"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 405, name)

    def test_manual_check_in_and_duplicate(self):
        data = {"employee": self.employee.id, "shift": self.morning.id, "time": "09:30"}
        with frozen(9, 30):
            self.client.post(reverse("dashboard_manual_check_in"), data)
            response = self.client.post(reverse("dashboard_manual_check_in"), data)
        self.assertEqual(AttendanceLog.objects.filter(user=self.employee).count(), 1)
        self.assertIn("zaten giriş kaydı var", " ".join(self.messages_of(response)))

    def test_manual_check_in_uses_the_real_arrival_time(self):
        with frozen(9, 30):
            self.client.post(reverse("dashboard_manual_check_in"),
                             {"employee": self.employee.id, "shift": self.morning.id, "time": "08:55"})
        log = AttendanceLog.objects.get(user=self.employee)
        self.assertEqual(log.check_in_at, at(8, 55))
        self.assertEqual(log.status, "on_time")
        self.assertEqual(log.source, "manual")

    def test_manual_check_in_in_the_future_is_rejected(self):
        with frozen(9, 30):
            self.client.post(reverse("dashboard_manual_check_in"),
                             {"employee": self.employee.id, "shift": self.morning.id, "time": "11:00"})
        self.assertFalse(AttendanceLog.objects.exists())

    def test_manual_check_in_with_bad_ids_does_not_crash(self):
        for data in [{"employee": "abc", "shift": self.morning.id}, {"employee": self.staff.id, "shift": "1"},
                     {"employee": self.employee.id, "shift": "99999"}]:
            response = self.client.post(reverse("dashboard_manual_check_in"), data)
            self.assertEqual(response.status_code, 302, data)
        self.assertFalse(AttendanceLog.objects.exists())

    def test_remove_log_only_for_today(self):
        old = AttendanceLog.objects.create(
            user=self.employee, work_date=TODAY - timedelta(days=1),
            check_in_at=at(9, 0, TODAY - timedelta(days=1)), status="on_time",
        )
        new = AttendanceLog.objects.create(
            user=self.employee, work_date=TODAY, check_in_at=at(9, 0), status="on_time",
        )
        with frozen(10, 0):
            self.client.post(reverse("dashboard_remove_log"), {"log_id": old.id})
            self.client.post(reverse("dashboard_remove_log"), {"log_id": "abc"})
            self.client.post(reverse("dashboard_remove_log"), {"log_id": new.id})
        self.assertTrue(AttendanceLog.objects.filter(pk=old.pk).exists())
        self.assertFalse(AttendanceLog.objects.filter(pk=new.pk).exists())


class NightShiftAndStateTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.night = Shift.objects.create(
            name="Gece", start_time=time(22, 0), end_time=time(2, 0), grace_minutes=10
        )
        self.yesterday = TODAY - timedelta(days=1)

    def scan(self, hour, minute=0):
        from .services import scan_attendance

        payload = qr_utils.generate_qr_payload(self.workplace.id)
        moment = at(hour, minute)
        with frozen(hour, minute):
            return scan_attendance(self.employee, qr_token=payload, latitude=WORK_LAT,
                                   longitude=WORK_LON, accuracy=15, at=moment)

    def open_yesterday(self, shift):
        return AttendanceLog.objects.create(
            user=self.employee, shift=shift, work_date=self.yesterday,
            check_in_at=at(shift.start_time.hour, 0, self.yesterday), status="on_time",
        )

    def test_shift_knows_it_crosses_midnight(self):
        self.assertTrue(self.night.crosses_midnight)
        self.assertFalse(self.morning.crosses_midnight)

    def test_after_midnight_scan_closes_last_nights_record(self):
        log = self.open_yesterday(self.night)
        action, closed, _ = self.scan(1, 30)
        self.assertEqual(action, "check_out")
        self.assertEqual(closed.pk, log.pk)
        log.refresh_from_db()
        self.assertEqual(log.check_out_at, at(1, 30))
        self.assertFalse(AttendanceLog.objects.filter(work_date=TODAY).exists())

    def test_night_record_is_not_closed_after_the_grace_period(self):
        log = self.open_yesterday(self.night)
        self.plan(self.employee, TODAY, self.morning)
        action, new_log, _ = self.scan(8, 55)
        self.assertEqual(action, "check_in")
        self.assertEqual(new_log.work_date, TODAY)
        log.refresh_from_db()
        self.assertIsNone(log.check_out_at)

    def test_forgotten_day_shift_is_left_open_and_marked(self):
        from .services import STATE_IN, STATE_MISSING_OUT, attendance_state

        log = self.open_yesterday(self.morning)
        self.plan(self.employee, TODAY, self.morning)
        action, _, _ = self.scan(8, 55)
        self.assertEqual(action, "check_in")
        log.refresh_from_db()
        self.assertIsNone(log.check_out_at)
        self.assertEqual(attendance_state(log, at(8, 55)), STATE_MISSING_OUT)
        today_log = AttendanceLog.objects.get(work_date=TODAY)
        self.assertEqual(attendance_state(today_log, at(12, 0)), STATE_IN)


class ManualCheckOutTests(BaseCase):
    url = reverse("dashboard_manual_check_out")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.log = AttendanceLog.objects.create(
            user=self.employee, shift=self.morning, work_date=TODAY - timedelta(days=1),
            check_in_at=at(9, 0, TODAY - timedelta(days=1)), status="on_time",
        )

    def test_staff_enters_the_check_out_time(self):
        with frozen(10, 0):
            self.client.post(self.url, {"log_id": self.log.id, "check_out_at": "2026-12-01T17:30"})
        self.log.refresh_from_db()
        self.assertEqual(self.log.check_out_at, at(17, 30, TODAY - timedelta(days=1)))

    def test_bad_times_and_ids_are_rejected_without_crashing(self):
        for data in [
            {"log_id": self.log.id, "check_out_at": "2026-12-01T08:00"},
            {"log_id": self.log.id, "check_out_at": "2026-12-09T08:00"},
            {"log_id": self.log.id, "check_out_at": "bozuk"},
            {"log_id": "abc", "check_out_at": "2026-12-01T17:30"},
        ]:
            with frozen(10, 0):
                response = self.client.post(self.url, data)
            self.assertEqual(response.status_code, 302, data)
        self.log.refresh_from_db()
        self.assertIsNone(self.log.check_out_at)

    def test_dashboard_lists_open_records_from_previous_days(self):
        with frozen(10, 0):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Çıkışı yapılmamış önceki kayıtlar")
        self.assertContains(response, "Çıkış yok")


class ActivityFeedTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        from .services import SOURCE_MANUAL, SOURCE_QR, record_check_in

        self.qr_log = record_check_in(self.employee, at=at(8, 55), shift=self.morning, source=SOURCE_QR)
        self.qr_log.check_out_at = at(17, 0)
        self.qr_log.save()
        other = User.objects.create_user("mehmet", password="x", first_name="<b>Mehmet</b>")
        self.manual_log = record_check_in(other, at=at(9, 30), shift=self.morning, source=SOURCE_MANUAL)

    def test_dashboard_shows_check_ins_check_outs_and_manual_flag(self):
        with frozen(17, 30):
            response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Ayşe Yılmaz saat 08:55 itibarıyla giriş yaptı.")
        self.assertContains(response, "Ayşe Yılmaz saat 17:00 çıkış yaptı. Çalışılan süre: 8 sa 5 dk.")
        self.assertContains(response, "[MANUEL - GEÇ]")
        self.assertEqual(self.manual_log.source, "manual")

    def test_api_returns_escaped_html_and_a_stamp_that_changes(self):
        with frozen(17, 30):
            first = self.client.get(reverse("latest_notifications_api")).json()
        self.assertIn("&lt;b&gt;Mehmet&lt;/b&gt;", first["activity_html"])
        self.assertNotIn("<b>Mehmet</b>", first["activity_html"])
        self.assertIn("Ayşe Yılmaz", first["today_html"])

        self.manual_log.check_out_at = at(17, 20)
        self.manual_log.save()
        with frozen(17, 30):
            second = self.client.get(reverse("latest_notifications_api")).json()
        self.assertNotEqual(first["stamp"], second["stamp"])


class QrScreenTests(BaseCase):
    def test_staff_creates_a_screen_account(self):
        from .forms import active_employees

        self.client.force_login(self.staff)
        self.client.post(
            reverse("employees_manage"),
            {"action": "create_employee", "full_name": "Tezgah Tableti", "username": "tezgah",
             "password": "Ekran-Sifre-2026", "account_type": "screen"},
        )
        screen = User.objects.get(username="tezgah")
        self.assertTrue(screen.groups.filter(name="Ekran").exists())
        self.assertNotIn(screen, list(active_employees()))

    def test_screen_login_lasts_long_and_employee_login_does_not(self):
        cache.clear()
        screen = User.objects.create_user("tezgah", password="Ekran-Sifre-2026")
        screen.groups.add(Group.objects.get(name="Ekran"))
        self.client.post(reverse("login"), {"username": "tezgah", "password": "Ekran-Sifre-2026"})
        self.assertGreater(self.client.session.get_expiry_age(), 300 * 24 * 3600)

        self.client.post(reverse("logout"))
        self.client.post(reverse("login"), {"username": "ayse", "password": "Calisan-Sifre-123"})
        self.assertLess(self.client.session.get_expiry_age(), 30 * 24 * 3600)

    def test_qr_is_an_svg_and_never_cached(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("qr_token_api"))
        data = response.json()
        self.assertTrue(data["qr_src"].startswith("data:image/svg+xml;base64,"))
        self.assertIn("no-store", response["Cache-Control"])
        page = self.client.get(reverse("qr_display"))
        self.assertContains(page, "data:image/svg+xml;base64,")
        self.assertContains(page, "Bu kodu okut")


class HistoryTests(BaseCase):
    url = reverse("history")
    excel_url = reverse("history_export_excel")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        d1, d2 = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
        AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=d1,
                                     check_in_at=at(9, 0, d1), check_out_at=at(17, 0, d1), status="on_time")
        AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=d2,
                                     check_in_at=at(9, 20, d2), status="late", late_minutes=20, source="manual")
        self.mehmet = User.objects.create_user("mehmet", password="x", first_name="Mehmet", last_name="Kaya")
        AttendanceLog.objects.create(user=self.mehmet, shift=self.morning, work_date=d1,
                                     check_in_at=at(9, 0, d1), check_out_at=at(13, 30, d1), status="on_time")
        old = TODAY - timedelta(days=40)
        AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=old,
                                     check_in_at=at(9, 0, old), check_out_at=at(17, 0, old), status="on_time")
        self.query = {"start": (TODAY - timedelta(days=7)).isoformat(), "end": TODAY.isoformat()}

    def totals_by_name(self, response):
        return {row["name"]: row for row in response.context["totals"]}

    def test_page_lists_records_and_totals(self):
        with frozen(10, 0):
            response = self.client.get(self.url, self.query)
        totals = self.totals_by_name(response)
        self.assertEqual(len(response.context["logs"]), 3)
        ayse = totals["Ayşe Yılmaz"]
        self.assertEqual((ayse["days"], ayse["worked"], ayse["late_count"], ayse["missing_out"]), (2, "8:00", 1, 1))
        self.assertEqual(totals["Mehmet Kaya"]["worked"], "4:30")
        self.assertContains(response, "Çıkış yok")
        self.assertContains(response, "Manuel")

    def test_excel_has_the_same_totals_as_the_page(self):
        import io
        import openpyxl

        with frozen(10, 0):
            response = self.client.get(self.excel_url, self.query)
        self.assertIn("spreadsheetml", response["Content-Type"])
        book = openpyxl.load_workbook(io.BytesIO(response.content))
        records = list(book["Kayitlar"].values)
        self.assertEqual(records[2], ("Tarih", "Çalışan", "Giriş", "Çıkış", "Süre (sa:dk)", "Gecikme (dk)", "Kaynak"))
        self.assertEqual(len(records[3:]), 3)
        summary = {row[0]: row for row in list(book["Toplamlar"].values)[1:]}
        self.assertEqual(summary["Ayşe Yılmaz"][1:], (2, "8:00", 1, 1))
        self.assertEqual(summary["Mehmet Kaya"][2], "4:30")

    def test_filter_by_employee(self):
        with frozen(10, 0):
            response = self.client.get(self.url, {**self.query, "employee": self.mehmet.id})
        self.assertEqual(list(self.totals_by_name(response)), ["Mehmet Kaya"])

    def test_deactivated_employee_is_still_selectable(self):
        self.mehmet.is_active = False
        self.mehmet.save()
        with frozen(10, 0):
            response = self.client.get(self.url, {**self.query, "employee": self.mehmet.id})
        self.assertEqual(list(self.totals_by_name(response)), ["Mehmet Kaya"])

    def test_default_range_covers_the_recent_fourteen_days(self):
        with frozen(10, 0):
            response = self.client.get(self.url)
        form = response.context["form"]
        self.assertEqual(form.cleaned_data["start"], TODAY - timedelta(days=13))
        self.assertEqual(form.cleaned_data["end"], TODAY)

    def test_bad_ranges_are_rejected_without_crashing(self):
        for query in [{"start": "2026-12-10", "end": "2026-12-01"},
                      {"start": "2025-01-01", "end": "2026-12-01"},
                      {"start": "bozuk", "end": "2026-12-01"}]:
            with frozen(10, 0):
                page = self.client.get(self.url, query)
                excel = self.client.get(self.excel_url, query)
            self.assertEqual(page.status_code, 200, query)
            self.assertEqual(page.context["logs"], [], query)
            self.assertEqual(excel.status_code, 302, query)

    def test_employees_cannot_open_history(self):
        self.client.force_login(self.employee)
        for url in [self.url, self.excel_url]:
            self.assertRedirects(self.client.get(url), reverse("profile"), fetch_redirect_response=False)


class TeamPlanTests(BaseCase):
    def test_profile_shows_the_team_week_with_day_off_for_empty_days(self):
        coworker = User.objects.create_user("mehmet", password="x", first_name="Mehmet", last_name="Kaya")
        screen = User.objects.create_user("tezgah", password="x")
        screen.groups.add(Group.objects.get(name="Ekran"))
        self.plan(coworker, TODAY, self.morning)
        self.client.force_login(self.employee)
        with frozen(10, 0):
            response = self.client.get(reverse("profile"))
        team = {member["name"]: member["days"] for member in response.context["team_plan"]}
        self.assertNotIn("tezgah", team)
        self.assertEqual(team["Mehmet Kaya"][TODAY.weekday()], "Sabah")
        self.assertEqual(team["Ayşe Yılmaz"], ["İzinli"] * 7)
        self.assertContains(response, "Ekibin Bu Haftaki Planı")


class EmployeeRequestNotificationTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.employee)

    def test_shift_swap_creation_notifies_managers(self):
        target = User.objects.create_user("mehmet", password="Calisan-Sifre-123", first_name="Mehmet")
        evening = Shift.objects.create(
            name="Akşam", start_time=time(17, 0), end_time=time(23, 0), grace_minutes=10
        )
        requester_date = TODAY + timedelta(days=1)
        target_date = TODAY + timedelta(days=2)
        self.plan(self.employee, requester_date, self.morning)
        self.plan(target, target_date, evening)

        with mock.patch("attendance.services._schedule_staff_push") as notify_staff:
            with frozen(10, 0):
                response = self.client.post(
                    reverse("employee_swap_create"),
                    {
                        "target_user": target.id,
                        "requester_date": requester_date.isoformat(),
                        "target_date": target_date.isoformat(),
                    },
                )

        self.assertRedirects(response, reverse("employee_swap"), fetch_redirect_response=False)
        self.assertTrue(ShiftSwapRequest.objects.filter(requester=self.employee).exists())
        notify_staff.assert_called_once()
        self.assertEqual(notify_staff.call_args.args[0], "Yeni Vardiya Takas Talebi")
        self.assertIn("Ayşe Yılmaz", notify_staff.call_args.args[1])
        self.assertEqual(notify_staff.call_args.kwargs["url"], "/dashboard/")

    def test_shift_preference_submission_notifies_managers(self):
        target_date = TODAY + timedelta(days=1)

        with mock.patch("attendance.services._schedule_staff_push") as notify_staff:
            response = self.client.post(
                reverse("employee_preference_save"),
                {
                    "target_date": target_date.isoformat(),
                    "preference_type": ShiftPreference.PREF_UNAVAILABLE,
                    "note": "Kişisel izin",
                },
            )

        self.assertRedirects(response, reverse("employee_preferences"), fetch_redirect_response=False)
        self.assertTrue(ShiftPreference.objects.filter(user=self.employee, target_date=target_date).exists())
        notify_staff.assert_called_once()
        self.assertEqual(notify_staff.call_args.args[0], "Yeni Vardiya / İzin Tercihi")
        self.assertIn("İzin İstiyor", notify_staff.call_args.args[1])
        self.assertEqual(notify_staff.call_args.kwargs["url"], "/dashboard/plan/")


class RedesignedPagesTests(BaseCase):
    def test_plan_page_shows_one_week_and_keeps_it_in_the_url(self):
        self.client.force_login(self.staff)
        with frozen(10, 0):
            week2 = self.client.get(reverse("dashboard_plan"), {"hafta": 2})
            bad = self.client.get(reverse("dashboard_plan"), {"hafta": "99"})
        self.assertEqual(week2.context["number"], 2)
        self.assertEqual(week2.context["week"]["week_start"], MONDAY + timedelta(days=7))
        self.assertEqual(len(week2.context["days"]), 7)
        self.assertEqual(bad.context["number"], 1)

    def test_saving_a_week_returns_to_the_same_week(self):
        self.client.force_login(self.staff)
        week3 = MONDAY + timedelta(days=14)
        with frozen(10, 0):
            response = self.client.post(reverse("dashboard_save_plan"), {
                "action": "save_week", "week_start_selected": week3.isoformat(),
                f"shift_{self.employee.id}_{week3.isoformat()}": str(self.morning.id),
            })
        self.assertRedirects(response, reverse("dashboard_plan") + "?hafta=3", fetch_redirect_response=False)
        self.assertTrue(WeeklyShiftPlan.objects.filter(week_start=week3, user=self.employee).exists())

    def test_past_days_are_locked_in_the_plan(self):
        self.client.force_login(self.staff)
        with frozen(10, 0):
            response = self.client.get(reverse("dashboard_plan"))
        self.assertContains(response, f'name="shift_{self.employee.id}_{(TODAY - timedelta(days=1)).isoformat()}" disabled')
        self.assertContains(response, "geçmiş gün")

    def test_employee_home_status_band_follows_the_day(self):
        self.client.force_login(self.employee)
        with frozen(8, 0):
            self.assertEqual(self.client.get(reverse("profile")).context["status"]["kind"], "off")
        self.plan(self.employee, TODAY, self.morning)
        with frozen(8, 0):
            status = self.client.get(reverse("profile")).context["status"]
        self.assertEqual((status["kind"], status["action"]), ("todo", "Giriş için okut"))
        log = AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=TODAY,
                                           check_in_at=at(8, 55), status="on_time")
        with frozen(12, 0):
            response = self.client.get(reverse("profile"))
        self.assertEqual(response.context["status"]["kind"], "in")
        self.assertContains(response, "İçeridesiniz")
        self.assertContains(response, "Çıkış için okut")
        log.check_out_at = at(17, 0)
        log.save()
        with frozen(17, 30):
            status = self.client.get(reverse("profile")).context["status"]
        self.assertEqual((status["kind"], status["action"]), ("done", None))

    def test_employee_sees_yesterdays_missing_check_out(self):
        yesterday = TODAY - timedelta(days=1)
        AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=yesterday,
                                     check_in_at=at(9, 0, yesterday), status="on_time")
        self.client.force_login(self.employee)
        with frozen(10, 0):
            response = self.client.get(reverse("profile"))
        self.assertEqual(len(response.context["missing"]), 1)
        self.assertContains(response, "Çıkış saatini yöneticiniz girecek.")

    def test_dashboard_counts(self):
        yesterday = TODAY - timedelta(days=1)
        other = User.objects.create_user("mehmet", password="x")
        AttendanceLog.objects.create(user=self.employee, shift=self.morning, work_date=TODAY,
                                     check_in_at=at(9, 30), status="late", late_minutes=30)
        AttendanceLog.objects.create(user=other, shift=self.morning, work_date=yesterday,
                                     check_in_at=at(9, 0, yesterday), status="on_time")
        self.client.force_login(self.staff)
        with frozen(12, 0):
            counts = self.client.get(reverse("dashboard")).context["counts"]
        self.assertEqual(counts, {"in": 1, "late": 1, "missing": 1})

    def test_pages_have_one_h1_and_main_landmark(self):
        self.client.force_login(self.staff)
        with frozen(10, 0):
            for name in ["dashboard", "dashboard_plan", "employees_manage", "history", "qr_display"]:
                html = self.client.get(reverse(name)).content.decode()
                self.assertEqual(html.count("<h1"), 1, name)
                self.assertIn("<main", html, name)


class EmployeePayrollTests(BaseCase):
    def test_employee_sees_only_own_payroll_and_can_select_a_period(self):
        other_employee = User.objects.create_user("mehmet", password="Calisan-Sifre-123", first_name="Mehmet")
        EmployeeCompensation.objects.create(user=self.employee, hourly_rate=100)
        EmployeeCompensation.objects.create(user=other_employee, hourly_rate=900)
        AttendanceLog.objects.create(
            user=self.employee,
            shift=self.morning,
            work_date=TODAY,
            check_in_at=at(9),
            check_out_at=at(13),
            status="on_time",
        )
        PayrollAdjustment.objects.create(
            user=self.employee,
            period_year=TODAY.year,
            period_month=TODAY.month,
            kind=PayrollAdjustment.KIND_BONUS,
            amount=50,
            note="Dönem primi",
        )
        PayrollAdjustment.objects.create(
            user=other_employee,
            period_year=TODAY.year,
            period_month=TODAY.month,
            kind=PayrollAdjustment.KIND_BONUS,
            amount=999,
            note="Başka çalışanın primi",
        )
        self.client.force_login(self.employee)

        with frozen(10, 0):
            response = self.client.get(reverse("employee_payroll"), {"ay": f"{TODAY.year}-{TODAY.month:02d}"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["payroll"]["gross_pay"], 400)
        self.assertEqual(response.context["payroll"]["net_pay"], 450)
        self.assertEqual(len(response.context["adjustments"]), 1)
        self.assertContains(response, "Hakedişim")
        self.assertContains(response, "Dönem primi")
        self.assertNotContains(response, "Mehmet")
        self.assertNotContains(response, "Başka çalışanın primi")
        self.assertContains(response, 'aria-current="page"')


class DayOffShiftMigrationTests(BaseCase):
    def test_converts_day_off_shift_and_keeps_others(self):
        from importlib import import_module

        from django.apps import apps

        migration = import_module("attendance.migrations.0008_convert_day_off_shift")
        day_off = Shift.objects.create(name="İzinli", start_time=time(0, 0), end_time=time(0, 0))
        self.plan(self.employee, TODAY, day_off)
        kept = self.plan(self.employee, TODAY + timedelta(days=1), self.morning)
        log = AttendanceLog.objects.create(user=self.employee, shift=day_off, work_date=TODAY - timedelta(days=3),
                                           check_in_at=at(9, 0, TODAY - timedelta(days=3)), status="on_time")

        migration.convert_day_off_shift(apps, None)

        self.assertFalse(Shift.objects.filter(pk=day_off.pk).exists())
        self.assertTrue(Shift.objects.filter(pk=self.morning.pk).exists())
        self.assertFalse(WeeklyShiftPlan.objects.filter(day_of_week=TODAY.weekday(), user=self.employee).exists())
        self.assertTrue(WeeklyShiftPlan.objects.filter(pk=kept.pk).exists())
        log.refresh_from_db()
        self.assertIsNone(log.shift)


class ServiceTests(BaseCase):
    def test_record_check_in_twice_raises_a_clear_error(self):
        from .services import AttendanceError, SOURCE_QR, record_check_in

        record_check_in(self.employee, at=at(9, 0), shift=self.morning, source=SOURCE_QR)
        with self.assertRaisesMessage(AttendanceError, "Bugün zaten giriş yaptınız."):
            record_check_in(self.employee, at=at(9, 5), shift=self.morning, source=SOURCE_QR)