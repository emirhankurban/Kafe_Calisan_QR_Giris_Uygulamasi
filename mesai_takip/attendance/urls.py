from django.contrib.auth import views as auth_views
from django.urls import path
from . import views
from .permissions import employee_required


urlpatterns = [
    path("", views.home_redirect, name="home"),
    path("sw.js", views.service_worker_view, name="service_worker"),
    path("login/", views.PanamaLoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("sifre/", employee_required(views.PanamaPasswordChangeView.as_view()), name="password_change"),
    path("qr/", views.qr_display_view, name="qr_display"),
    path("api/qr-token/", views.qr_token_api, name="qr_token_api"),
    path("scan/", views.scan_page_view, name="scan_page"),
    path("api/check-in/", views.check_in_api, name="check_in_api"),
    path("api/push/subscribe/", views.push_subscribe_api, name="push_subscribe_api"),
    path("profile/", views.profile_view, name="profile"),
    path("employees/", views.employees_manage_view, name="employees_manage"),
    path("schedule/export-excel/", views.export_weekly_plan_excel, name="export_weekly_plan_excel"),
    path("gecmis/", views.history_view, name="history"),
    path("gecmis/excel/", views.history_export_excel, name="history_export_excel"),
    path("dashboard/", views.dashboard_view, name="dashboard"),
    path("dashboard/plan/", views.dashboard_plan_view, name="dashboard_plan"),
    path("dashboard/vardiya-ekle/", views.dashboard_add_shift, name="dashboard_add_shift"),
    path("dashboard/plan-kaydet/", views.dashboard_save_plan, name="dashboard_save_plan"),
    path("dashboard/manuel-giris/", views.dashboard_manual_check_in, name="dashboard_manual_check_in"),
    path("dashboard/manuel-cikis/", views.dashboard_manual_check_out, name="dashboard_manual_check_out"),
    path("dashboard/kayit-sil/", views.dashboard_remove_log, name="dashboard_remove_log"),
    path("api/notifications/", views.latest_notifications_api, name="latest_notifications_api"),
    path("yonetim/vardiyalar/", views.shifts_manage_view, name="shifts_manage"),
]