"""Table QR codes.

Printed mode (restaurant.qr_expiry_minutes is None): a table keeps one code until staff
replace it, so printed table cards keep working.

Timed mode: every code expires `qr_expiry_minutes` after it is issued, and closing a table
issues a new one, so a photo of an old code is useless. Guests already seated keep their
session; expiry only stops *new* people joining with an old code.
"""

import secrets
from datetime import UTC, datetime, timedelta

from app.models import DiningTable, Restaurant


def issue_qr(table: DiningTable, restaurant: Restaurant) -> None:
    table.qr_token = secrets.token_urlsafe(16)
    table.qr_expires_at = (
        datetime.now(UTC) + timedelta(minutes=restaurant.qr_expiry_minutes)
        if restaurant.qr_expiry_minutes
        else None
    )


def qr_expired(table: DiningTable) -> bool:
    return table.qr_expires_at is not None and table.qr_expires_at <= datetime.now(UTC)
