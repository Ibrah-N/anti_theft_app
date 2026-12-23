"""Step 1.3: the read-only audit log viewer (admin only)."""

import pytest

from app.models.audit_event import ActorType
from app.models.user import UserRole
from app.services.audit import record_audit
from tests.conftest import auth_headers_for


@pytest.fixture
def headers(make_user):
    return auth_headers_for(make_user(role=UserRole.ADMIN.value))


def _add(db, n: int, action="test.event", **kw):
    for i in range(n):
        record_audit(db, action=action, actor_type=ActorType.SYSTEM, details={"n": i}, **kw)
    db.commit()


def test_newest_first_with_all_fields(client, db, headers):
    record_audit(
        db,
        action="first",
        actor_type=ActorType.USER,
        actor_id=7,
        target_type="device",
        target_id="X",
        ip="1.2.3.4",
    )
    record_audit(db, action="second", actor_type=ActorType.SYSTEM, details={"a": 1})
    db.commit()

    body = client.get("/api/admin/audit-events", headers=headers).json()
    assert [e["action"] for e in body["items"][:2]] == ["second", "first"]
    first = body["items"][1]
    assert first["actor_type"] == "user" and first["actor_id"] == "7"
    assert first["target_type"] == "device" and first["target_id"] == "X"
    assert first["ip"] == "1.2.3.4"
    assert first["occurred_at"]
    assert body["items"][0]["details"] == {"a": 1}


def test_filters(client, db, headers):
    _add(db, 2, action="device.created", target_type="device", target_id="STG-000001")
    _add(db, 1, action="device.created", target_type="device", target_id="STG-000002")
    _add(db, 1, action="auth.privileged_login", actor_id=5)

    def ids(**params):
        items = client.get("/api/admin/audit-events", params=params, headers=headers).json()[
            "items"
        ]
        return [(e["action"], e["target_id"], e["actor_id"]) for e in items]

    assert len(ids(action="device.created")) == 3
    assert len(ids(action="device.created", target_id="STG-000001")) == 2
    assert len(ids(target_type="device", target_id="STG-000002")) == 1
    assert ids(actor_id="5") == [("auth.privileged_login", None, "5")]
    assert ids(action="nothing.like.this") == []


def test_paging_walks_back_through_every_event_once(client, db, headers):
    _add(db, 7, action="paged")
    seen: list[int] = []
    before = None
    pages = 0
    while True:
        params = {"action": "paged", "limit": 3, **({"before_id": before} if before else {})}
        body = client.get("/api/admin/audit-events", params=params, headers=headers).json()
        seen += [e["id"] for e in body["items"]]
        pages += 1
        before = body["next_before_id"]
        if before is None:
            break
    assert pages == 3  # 3 + 3 + 1
    assert len(seen) == 7 == len(set(seen))
    assert seen == sorted(seen, reverse=True)


def test_exactly_one_full_page_has_no_next_page(client, db, headers):
    _add(db, 3, action="exact")
    body = client.get(
        "/api/admin/audit-events", params={"action": "exact", "limit": 3}, headers=headers
    ).json()
    assert len(body["items"]) == 3
    assert body["next_before_id"] is None


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 201}, {"before_id": 0}, {"limit": "many"}]
)
def test_bad_paging_parameters_are_refused(client, headers, params):
    assert client.get("/api/admin/audit-events", params=params, headers=headers).status_code == 422


def test_the_log_cannot_be_changed_through_the_api(client, headers):
    for method in ("post", "put", "patch", "delete"):
        response = getattr(client, method)("/api/admin/audit-events", headers=headers)
        assert response.status_code == 405
