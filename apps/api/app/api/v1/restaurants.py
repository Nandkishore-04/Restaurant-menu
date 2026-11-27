"""Restaurant onboarding, tables and table sessions (staff only)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import FLOOR_STAFF, MENU_EDITORS, Pub, Staff, require_member
from app.core.config import get_settings
from app.db.session import system_session, tenant_session
from app.models import (
    CartItem,
    DiningTable,
    MemberRole,
    Restaurant,
    RestaurantMember,
    SessionStatus,
    TableSession,
)
from app.schemas.restaurant import (
    MyRestaurantOut,
    RestaurantCreate,
    RestaurantOut,
    RestaurantUpdate,
    TableCreate,
    TableOut,
)
from app.services.errors import Conflict, NotFound
from app.services.qr import issue_qr
from app.services.realtime import session_channel

router = APIRouter(prefix="/v1", tags=["restaurants"])


def _table_out(table: DiningTable) -> TableOut:
    return TableOut.model_validate(
        {
            **{
                c: getattr(table, c)
                for c in ("id", "label", "seats", "is_active", "qr_token", "qr_expires_at")
            },
            "qr_url": f"{get_settings().public_web_url}/t/{table.qr_token}",
        }
    )


@router.post("/restaurants", response_model=RestaurantOut, status_code=status.HTTP_201_CREATED)
async def create_restaurant(body: RestaurantCreate, staff: Staff) -> Restaurant:
    """Self-serve onboarding: the caller becomes the owner."""
    try:
        async with system_session() as db:
            restaurant = Restaurant(**body.model_dump())
            db.add(restaurant)
            await db.flush()
            db.add(
                RestaurantMember(
                    restaurant_id=restaurant.id,
                    user_id=staff.user_id,
                    role=MemberRole.OWNER,
                    email=staff.email,
                )
            )
            await db.flush()
            await db.refresh(restaurant)
    except IntegrityError as exc:
        raise Conflict("That restaurant URL (slug) is already taken") from exc
    return restaurant


@router.patch(
    "/restaurants/{restaurant_id}",
    response_model=RestaurantOut,
    dependencies=[Depends(require_member(MENU_EDITORS))],
)
async def update_restaurant(restaurant_id: UUID, body: RestaurantUpdate) -> Restaurant:
    async with tenant_session(restaurant_id) as db:
        restaurant = await db.get(Restaurant, restaurant_id)
        if restaurant is None:
            raise NotFound("Restaurant not found")
        changes = body.model_dump(exclude_unset=True)
        for field in ("name", "tax_rate_bps", "prices_include_tax"):
            if changes.get(field, 0) is None:
                del changes[field]
        was_timed = restaurant.qr_expiry_minutes is not None
        for field, value in changes.items():
            setattr(restaurant, field, value)
        if "qr_expiry_minutes" in changes:
            await _apply_qr_mode(db, restaurant, was_timed)
        await db.flush()
        await db.refresh(restaurant)
    return restaurant


async def _apply_qr_mode(db: AsyncSession, restaurant: Restaurant, was_timed: bool) -> None:
    """Switching to timed: existing codes (e.g. printed cards) expire after the new limit.
    Switching to printed: no code expires any more."""
    tables = (await db.scalars(select(DiningTable))).all()
    if restaurant.qr_expiry_minutes and not was_timed:
        until = datetime.now(UTC) + timedelta(minutes=restaurant.qr_expiry_minutes)
        for t in tables:
            t.qr_expires_at = until
    elif restaurant.qr_expiry_minutes is None:
        for t in tables:
            t.qr_expires_at = None


@router.get("/me/restaurants", response_model=list[MyRestaurantOut])
async def my_restaurants(staff: Staff) -> list[MyRestaurantOut]:
    async with system_session() as db:
        rows = (
            await db.execute(
                select(Restaurant, RestaurantMember.role)
                .join(RestaurantMember, RestaurantMember.restaurant_id == Restaurant.id)
                .where(RestaurantMember.user_id == staff.user_id)
                .order_by(Restaurant.name)
            )
        ).all()
    return [
        MyRestaurantOut(restaurant=RestaurantOut.model_validate(r), role=role) for r, role in rows
    ]


@router.post(
    "/restaurants/{restaurant_id}/tables",
    response_model=TableOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_member(MENU_EDITORS))],
)
async def create_table(restaurant_id: UUID, body: TableCreate) -> TableOut:
    try:
        async with tenant_session(restaurant_id) as db:
            restaurant = (await db.execute(select(Restaurant))).scalar_one()
            table = DiningTable(restaurant_id=restaurant_id, label=body.label, seats=body.seats)
            issue_qr(table, restaurant)
            db.add(table)
            await db.flush()
            await db.refresh(table)
    except IntegrityError as exc:
        raise Conflict(f"Table '{body.label}' already exists") from exc
    return _table_out(table)


@router.get(
    "/restaurants/{restaurant_id}/tables",
    response_model=list[TableOut],
    dependencies=[Depends(require_member())],
)
async def list_tables(restaurant_id: UUID) -> list[TableOut]:
    async with tenant_session(restaurant_id) as db:
        tables = (await db.scalars(select(DiningTable).order_by(DiningTable.label))).all()
    return [_table_out(t) for t in tables]


@router.post(
    "/restaurants/{restaurant_id}/table-sessions/{session_id}/close",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def close_session(
    restaurant_id: UUID,
    session_id: UUID,
    pub: Pub,
    _: Annotated[RestaurantMember, Depends(require_member(FLOOR_STAFF))],
) -> None:
    """Party has left: close the session so old guest tokens stop working."""
    async with tenant_session(restaurant_id) as db:
        session = await db.get(TableSession, session_id, with_for_update=True)
        if session is None:
            raise NotFound("Session not found")
        if session.status == SessionStatus.OPEN:
            session.status = SessionStatus.CLOSED
            session.closed_at = datetime.now(UTC)
            await db.execute(delete(CartItem).where(CartItem.session_id == session_id))
            # Timed QR mode: the leaving party's code (or a photo of it) stops working.
            restaurant = (await db.execute(select(Restaurant))).scalar_one()
            if restaurant.qr_expiry_minutes:
                table = await db.get(DiningTable, session.table_id)
                if table is not None:
                    issue_qr(table, restaurant)
    await pub.publish(session_channel(session_id), "session_closed", {})
