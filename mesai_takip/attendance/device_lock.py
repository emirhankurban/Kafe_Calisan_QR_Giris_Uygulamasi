import json
from django.utils import timezone
from .models import EmployeeDeviceLock
from .permissions import is_screen_account

DEVICE_COOKIE_NAME = "panama_device_id"


def is_device_lock_required(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or is_screen_account(user):
        return False
    return True


def extract_device_id(request):
    device_id = ""

    if request.method == "POST":
        val = request.POST.get("device_id")
        if isinstance(val, str):
            device_id = val.strip()

    if not device_id and request.content_type and "application/json" in request.content_type:
        try:
            body = json.loads(request.body or "{}")
            if isinstance(body, dict) and isinstance(body.get("device_id"), str):
                device_id = body["device_id"].strip()
        except (ValueError, TypeError):
            pass

    if not device_id:
        header_val = request.META.get("HTTP_X_DEVICE_ID")
        if isinstance(header_val, str):
            device_id = header_val.strip()

    if not device_id:
        cookie_val = request.COOKIES.get(DEVICE_COOKIE_NAME)
        if isinstance(cookie_val, str):
            device_id = cookie_val.strip()

    if len(device_id) < 8 or len(device_id) > 128:
        return ""
    return device_id


def verify_or_bind_device(user, request):
    if not is_device_lock_required(user):
        return True, ""

    device_id = extract_device_id(request)
    if not device_id:
        return False, "Cihaz kimliği doğrulanamadı. Lütfen sayfayı yenileyip tekrar deneyin."

    user_agent = (request.META.get("HTTP_USER_AGENT") or "")[:255]
    lock, _ = EmployeeDeviceLock.objects.get_or_create(user=user)

    if not lock.device_id:
        lock.device_id = device_id
        lock.device_label = user_agent
        lock.locked_at = timezone.now()
        lock.save(update_fields=["device_id", "device_label", "locked_at", "updated_at"])
        return True, ""

    if lock.device_id != device_id:
        return False, "Bu hesap başka bir cihaza tanımlı. Cihaz değişikliği için yöneticinizden cihaz kilidini sıfırlamasını isteyin."

    if user_agent and lock.device_label != user_agent:
        lock.device_label = user_agent
        lock.save(update_fields=["device_label", "updated_at"])

    return True, ""


def reset_user_device_lock(user):
    lock, _ = EmployeeDeviceLock.objects.get_or_create(user=user)
    lock.device_id = ""
    lock.device_label = ""
    lock.locked_at = None
    lock.save(update_fields=["device_id", "device_label", "locked_at", "updated_at"])
    return lock