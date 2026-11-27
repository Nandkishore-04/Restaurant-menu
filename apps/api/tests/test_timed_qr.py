import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import system_session
from app.models import DiningTable, MemberRole, RestaurantMember
from tests.conftest import auth, staff_token


async def _expire(table_id: str) -> None:
    async with system_session() as db:
        await db.execute(
            update(DiningTable)
            .where(DiningTable.id == uuid.UUID(table_id))
            .values(qr_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )


async def _member(rest, role: MemberRole) -> dict[str, str]:
    uid = uuid.uuid4()
    async with system_session() as db:
        db.add(RestaurantMember(restaurant_id=uuid.UUID(rest["id"]), user_id=uid, role=role))
    return auth(staff_token(uid))


async def _join(client, qr: str, name: str = "G"):
    return await client.post(f"/v1/public/tables/{qr}/sessions", json={"guest_name": name})


async def test_printed_mode_is_unchanged(client, make_restaurant) -> None:
    rest = await make_restaurant()
    assert rest["table"]["qr_expires_at"] is None
    g = (await _join(client, rest["qr_token"])).json()
    r = await client.post(
        f"/v1/restaurants/{rest['id']}/table-sessions/{g['session_id']}/close",
        headers=auth(rest["owner"]),
    )
    assert r.status_code == 204
    # Printed cards must keep working after a table is closed.
    assert (await client.get(f"/v1/public/tables/{rest['qr_token']}/menu")).status_code == 200


async def test_timed_mode_expiry_and_seated_guests(client, make_restaurant) -> None:
    rest = await make_restaurant()
    base, owner = f"/v1/restaurants/{rest['id']}", auth(rest["owner"])
    r = await client.patch(base, json={"qr_expiry_minutes": 60}, headers=owner)
    assert r.json()["qr_expiry_minutes"] == 60

    # Switching on starts the clock for existing codes (e.g. printed cards).
    tables = (await client.get(f"{base}/tables/live", headers=owner)).json()
    expires = datetime.fromisoformat(tables[0]["qr_expires_at"])
    assert timedelta(minutes=55) < expires - datetime.now(UTC) <= timedelta(minutes=60)
    new_table = (await client.post(f"{base}/tables", json={"label": "T9"}, headers=owner)).json()
    assert new_table["qr_expires_at"] is not None

    seated = (await _join(client, rest["qr_token"], "Seated")).json()
    await _expire(rest["table"]["id"])

    # Expired code: nobody new can open the menu or join...
    r = await client.get(f"/v1/public/tables/{rest['qr_token']}/menu")
    assert r.status_code == 410 and "expired" in r.json()["detail"]
    assert (await _join(client, rest["qr_token"])).status_code == 410
    # ...but guests already at the table carry on.
    h = auth(seated["guest_token"])
    assert (await client.get("/v1/public/session/cart", headers=h)).status_code == 200
    menu = await client.get("/v1/public/session/menu", headers=h)
    assert menu.status_code == 200 and menu.json()["table_label"] == "T1"
    r = await client.post(
        "/v1/public/session/cart/items",
        json={"menu_item_id": rest["items"]["Paneer Tikka"]},
        headers=h,
    )
    assert r.status_code == 200

    # Back to printed mode: nothing expires.
    await client.patch(base, json={"qr_expiry_minutes": None}, headers=owner)
    assert (await client.get(f"/v1/public/tables/{rest['qr_token']}/menu")).status_code == 200


async def test_waiter_issues_new_code_and_closing_replaces_it(client, make_restaurant) -> None:
    rest = await make_restaurant()
    base = f"/v1/restaurants/{rest['id']}"
    await client.patch(base, json={"qr_expiry_minutes": 30}, headers=auth(rest["owner"]))
    table_id, old = rest["table"]["id"], rest["qr_token"]

    waiter = await _member(rest, MemberRole.STAFF)
    cook = await _member(rest, MemberRole.KITCHEN)
    assert (
        await client.post(f"{base}/tables/{table_id}/rotate-qr", headers=cook)
    ).status_code == 403
    r = await client.post(f"{base}/tables/{table_id}/rotate-qr", headers=waiter)
    assert r.status_code == 200
    fresh = r.json()["qr_token"]
    assert fresh != old and r.json()["qr_expires_at"] is not None
    assert (await client.get(f"/v1/public/tables/{old}/menu")).status_code == 404

    # A party sits, leaves, and the waiter closes the table: their code dies.
    g = (await _join(client, fresh)).json()
    r = await client.post(f"{base}/table-sessions/{g['session_id']}/close", headers=waiter)
    assert r.status_code == 204
    assert (await client.get(f"/v1/public/tables/{fresh}/menu")).status_code == 404
    live = (await client.get(f"{base}/tables/live", headers=waiter)).json()
    next_code = next(t for t in live if t["id"] == table_id)["qr_token"]
    assert (await client.get(f"/v1/public/tables/{next_code}/menu")).status_code == 200


async def test_demo_tables_endpoint(client, make_restaurant) -> None:
    rest = await make_restaurant()
    assert (await client.get("/v1/public/demo/tables")).status_code == 404  # off by default

    slug = (await client.get("/v1/me/restaurants", headers=auth(rest["owner"]))).json()[0][
        "restaurant"
    ]["slug"]
    await client.patch(
        f"/v1/restaurants/{rest['id']}", json={"qr_expiry_minutes": 15}, headers=auth(rest["owner"])
    )
    await _expire(rest["table"]["id"])
    settings = get_settings()
    settings.demo_restaurant_slug = slug
    try:
        tables = (await client.get("/v1/public/demo/tables")).json()
    finally:
        settings.demo_restaurant_slug = None
    assert [t["label"] for t in tables] == ["T1"]
    # The expired code was renewed, so the demo link works.
    assert tables[0]["qr_token"] != rest["qr_token"]
    menu = await client.get(f"/v1/public/tables/{tables[0]['qr_token']}/menu")
    assert menu.status_code == 200
