"""Client-demo support. Disabled unless DEMO_RESTAURANT_SLUG is set."""

from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import system_session
from app.models import DiningTable, Restaurant
from app.services.errors import NotFound
from app.services.qr import issue_qr, qr_expired

router = APIRouter(prefix="/v1/public/demo", tags=["demo"])


class DemoTable(BaseModel):
    label: str
    qr_token: str
    qr_expires_at: datetime | None


@router.get("/tables", response_model=list[DemoTable])
async def demo_tables() -> list[DemoTable]:
    """Current QR codes of the demo restaurant's tables, renewing any that expired, so the
    demo launcher keeps working when that restaurant uses timed QR codes."""
    slug = get_settings().demo_restaurant_slug
    if not slug:
        raise NotFound("Demo is not enabled")
    async with system_session() as db:
        restaurant = await db.scalar(select(Restaurant).where(Restaurant.slug == slug))
        if restaurant is None or not restaurant.is_active:
            raise NotFound("Demo restaurant not found")
        tables = (
            await db.scalars(
                select(DiningTable)
                .where(DiningTable.restaurant_id == restaurant.id, DiningTable.is_active)
                .order_by(DiningTable.label)
            )
        ).all()
        for t in tables:
            if qr_expired(t):
                issue_qr(t, restaurant)
        await db.flush()
        return [
            DemoTable(label=t.label, qr_token=t.qr_token, qr_expires_at=t.qr_expires_at)
            for t in tables
        ]
