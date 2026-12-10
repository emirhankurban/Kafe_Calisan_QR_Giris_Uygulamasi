from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.http import JsonResponse
from django.shortcuts import redirect

SCREEN_GROUP = "Ekran"


def is_screen_account(user) -> bool:
    return user.is_authenticated and user.groups.filter(name=SCREEN_GROUP).exists()


def home_url_name(user) -> str:
    if user.is_staff:
        return "dashboard"
    if is_screen_account(user):
        return "qr_display"
    return "profile"


def _json_error(status, message):
    return JsonResponse({"ok": False, "error": message}, status=status)


def _guard(allowed, *, api):
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            user = request.user
            if not user.is_authenticated:
                if api:
                    return _json_error(401, "Oturumunuz kapanmış. Lütfen yeniden giriş yapın.")
                return redirect_to_login(request.get_full_path())
            if not allowed(user):
                if api:
                    return _json_error(403, "Bu işlem için yetkiniz yok.")
                return redirect(home_url_name(user))
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


def _is_staff(user):
    return user.is_staff


def _is_staff_or_screen(user):
    return user.is_staff or is_screen_account(user)


def _is_not_screen(user):
    return not is_screen_account(user)


staff_required = _guard(_is_staff, api=False)
staff_api_required = _guard(_is_staff, api=True)
screen_or_staff_required = _guard(_is_staff_or_screen, api=False)
screen_or_staff_api_required = _guard(_is_staff_or_screen, api=True)
employee_required = _guard(_is_not_screen, api=False)
employee_api_required = _guard(_is_not_screen, api=True)