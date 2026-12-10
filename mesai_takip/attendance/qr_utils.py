import base64
import hmac
import time

import qrcode
import qrcode.image.svg
from django.utils.crypto import salted_hmac

WINDOW_SECONDS = 30
_KEY_SALT = "attendance.qr"


def get_time_slot(offset_windows: int = 0) -> int:
    return int(time.time() // WINDOW_SECONDS) + offset_windows


def get_seconds_remaining() -> int:
    elapsed = int(time.time() % WINDOW_SECONDS)
    return WINDOW_SECONDS - elapsed


def _signature(workplace_id: int, slot: int) -> str:
    return salted_hmac(_KEY_SALT, f"{workplace_id}:{slot}", algorithm="sha256").hexdigest()[:16]


def generate_qr_payload(workplace_id: int, slot: int | None = None) -> str:
    if slot is None:
        slot = get_time_slot(0)
    return f"WP|{workplace_id}|{slot}|{_signature(workplace_id, slot)}"


def verify_qr_payload(payload: str, expected_workplace_id: int) -> bool:
    parts = (payload or "").strip().split("|")
    if len(parts) != 4 or parts[0] != "WP":
        return False

    try:
        wp_id = int(parts[1])
        slot = int(parts[2])
    except ValueError:
        return False

    if wp_id != expected_workplace_id:
        return False

    if slot not in {get_time_slot(0), get_time_slot(-1)}:
        return False

    return hmac.compare_digest(parts[3], _signature(wp_id, slot))


def qr_svg_data_uri(payload: str) -> str:
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=10, border=4)
    return "data:image/svg+xml;base64," + base64.b64encode(img.to_string()).decode("ascii")