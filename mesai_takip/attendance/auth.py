from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.cache import cache

MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60


def _key(username, request):
    ip = request.META.get("REMOTE_ADDR", "") if request is not None else ""
    return f"login-failures:{(username or '').strip().lower()}:{ip}"


def is_locked(username, request) -> bool:
    return cache.get(_key(username, request), 0) >= MAX_FAILURES


def _record_failure(username, request):
    key = _key(username, request)
    if not cache.add(key, 1, LOCKOUT_SECONDS):
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, LOCKOUT_SECONDS)


class RateLimitedModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(get_user_model().USERNAME_FIELD)
        if is_locked(username, request):
            return None

        user = super().authenticate(request, username=username, password=password, **kwargs)
        if user is None:
            _record_failure(username, request)
        else:
            cache.delete(_key(username, request))
        return user