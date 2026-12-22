"""Synthetic HTTP journey; the module entry point hosts isolated browser tests."""

import asyncio
import base64
import csv
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg import sql

from desk.app import create_app
from desk.db import migrate
from desk.exchange import verify_bundle
from desk.imports import HEADER

ORIGIN = "http://127.0.0.1:8000"
START = "2024-01-01T00:00:00Z"
END = "2025-01-01T00:00:00Z"
PERIOD = {"start": "2023-12-01", "end": "2025-01-02"}


def synthetic_app(db, root):
    (root / "exports").mkdir(mode=0o700)
    (root / "evidence").mkdir(mode=0o700)
    db.execute("""INSERT INTO job (work_key,status,attempts,last_error)
        VALUES ('import:private-key','failed',3,'private-detail')""")
    return create_app(db)


@pytest.fixture
def app(db, tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_EVIDENCE_ROOT", str(tmp_path / "evidence"))
    monkeypatch.setenv("DESK_EXPORT_ROOT", str(tmp_path / "exports"))
    return synthetic_app(db, tmp_path)


def call(app, path, body=None, headers=None, raw=None):
    async def send():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
            return await client.request(
                "GET" if body is None and raw is None else "POST",
                path,
                headers={"Origin": ORIGIN, "Content-Type": "application/json"}
                | (headers or {}),
                json=body,
                content=raw,
            )

    return asyncio.run(send())


def login(app):
    result = call(app, "/unlock", {"code": app.state.unlock_code})
    assert result.status_code == 204
    cookie = {"Cookie": result.headers["set-cookie"].split(";")[0]}
    initial = call(app, "/api/review", headers=cookie).json()
    return cookie | {"X-CSRF-Token": initial["csrf"]}


def draft():
    active = {"start": PERIOD["start"], "end": None}
    return {
        "owner_id": str(uuid4()),
        "expected_revision": 0,
        "effective": active,
        "accounts": [
            {
                "id": str(uuid4()),
                "private_key": str(uuid4()),
                "provider": "Synthetic",
                "entity": "Demo",
                "product": "Manual",
                "mode": "real",
                "kind": "native",
                "masked_label": label,
                "coverage": active,
                "exclusion_reason": None,
                "ownership": {
                    "status": "verified_sole",
                    "effective": active,
                    "evidence_id": str(uuid4()),
                    "share": "1",
                },
            }
            for label in ("First", "Second")
        ],
        "restrictions": [],
        "mandate": {
            "residency": "unknown",
            "income_definition": "unknown",
            "review_minutes": None,
            "monthly_target_aud": "12.50",
            "monthly_ceiling_aud": None,
            "source_validity_days": 3,
        },
    }


def upload(owner, account, revision, items):
    ref = str(uuid4())
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(HEADER.split(","))
    for n, (kind, day, amount) in enumerate(items, 1):
        details = (
            {}
            if kind != "control"
            else {
                "basis": "trade_date",
                "dimension": "cash",
                "precision": 2,
                "cut": day + "T00:00:00Z",
            }
        )
        writer.writerow(
            [
                account,
                ref,
                f"page:1/item:{n}",
                kind,
                str(uuid4()),
                date.fromisoformat(day) - timedelta(days=1),
                "",
                "",
                "",
                "AUD",
                amount,
                "",
                str(n),
                json.dumps(details),
            ]
        )
    return {
        "expected_revision": revision,
        "scope": {
            "owner_id": owner,
            "account_id": account,
            "source_ref": ref,
            "period": PERIOD,
            "basis": "trade_date",
            "zone": "UTC",
            "issued": None,
            "observed": END,
            "rights": "synthetic",
            "retain_until": None,
            "parser_version": "canonical/1",
            "mapping_version": "reviewed/1",
        },
        "canonical": stream.getvalue(),
        "original": base64.b64encode(json.dumps(items).encode()).decode(),
    }


@pytest.fixture
def owner_journey_case(app, tmp_path):
    headers = login(app)
    external = []

    def api(route, data=None, extra=None, expected=200):
        response = call(app, "/api/" + route, data, headers | (extra or {}))
        if (
            str(response.request.url).split("/api/")[0] != ORIGIN
            or response.is_redirect
        ):
            external.append(route)
        assert response.status_code == expected, (route, response.status_code)
        assert (
            "private-key" not in response.text and "private-detail" not in response.text
        )
        return response.json() if expected == 200 else response.status_code

    policy = draft()
    owner = policy["owner_id"]
    first, second = [a["id"] for a in policy["accounts"]]
    rev = api("onboard", policy)["revision"]
    stale = api("onboard", policy, expected=409)
    failed = upload(owner, first, rev, [])
    failed["canonical"] = "not the header"
    bad = api("previews", failed)
    assert bad["rows"][0]["status"] == "error"
    api("approvals", {"preview_id": bad["id"], "expected_revision": rev}, expected=422)

    def admit(account, items):
        nonlocal rev
        preview = api("previews", upload(owner, account, rev, items))
        assert all(
            row["status"] not in ("quarantine", "error") for row in preview["rows"]
        )
        rev = api("approvals", {"preview_id": preview["id"], "expected_revision": rev})[
            "revision"
        ]
        return preview

    admit(
        first, [("opening_cash", "2024-01-01", "100"), ("deposit", "2024-01-06", "100")]
    )
    controls = admit(
        first,
        [
            ("control", "2024-01-01", "100"),
            ("control", "2024-01-06", "200"),
            ("control", "2025-01-01", "200"),
        ],
    )
    admit(second, [("opening_cash", "2024-01-01", "50")])
    admit(second, [("control", "2025-01-01", "40")])
    rev = api(
        "reviews",
        {
            "expected_revision": rev,
            "streams": ["capital", "income", "costs"],
            "account_id": first,
            "document_id": controls["document_id"],
            "locator": "page:1/item:1",
            "starts_at": START,
            "ends_at": END,
            "complete": True,
        },
    )["revision"]
    at = {"X-Desk-As-Of": END}
    all_accounts = api("review", extra=at)
    assert {i["kind"] for i in all_accounts["review"]["items"]} >= {
        "failed_import",
        "stale_source",
    }
    assert all_accounts["valuation"]["nav_aud"] == "200"
    recon = all_accounts["valuation"]["reconciliation"]
    assert recon["verified_accounts"] == [first]
    assert any(c["delta"] == "-10" for c in recon["checks"])
    row = next(row for row in api("history") if row["kind"] == "deposit")
    evidence = api("evidence/" + row["id"])
    assert evidence["locator"] == "page:1/item:2" and evidence["data"]["gross"] == "100"
    assert evidence["available"] is True
    api("evidence/" + str(uuid4()), expected=404)
    selected = api("report", extra=at | {"X-Desk-Accounts": first})
    exported = api(
        "exports",
        {"expected_revision": rev, "digest": all_accounts["digest"], "fy": "2024-25"},
    )
    manifest = verify_bundle(
        tmp_path / "exports" / exported["bundle_id"], UUID(owner), "2024-25"
    )
    rev = api(
        "reviews",
        {
            "expected_revision": rev,
            "entry": {
                "digest": all_accounts["digest"],
                "minutes": 10,
                "reviewed_at": END,
                "statements": [{"account_id": first, "due_on": "2025-01-20"}],
            },
        },
    )["revision"]
    prior = api("review", extra=at)["prior"]
    assert prior["nav_delta"] is None and prior["reason"] == "scope_incomplete"
    api(
        "exports",
        {"expected_revision": rev, "digest": all_accounts["digest"], "fy": "2024-25"},
        expected=409,
    )
    return SimpleNamespace(
        deposit_change=selected["scorecard"]["change"],
        excluded_visible=second in recon["excluded"],
        export_verified=manifest.content_id == exported["manifest"]["content_id"],
        stale_status=stale,
        order_route=api("orders", {}, expected=404),
        external_requests=external,
    )


def test_owner_journey(owner_journey_case):
    r = owner_journey_case
    assert r.deposit_change == "0" and r.excluded_visible and r.export_verified
    assert r.stale_status == 409 and r.order_route == 404 and not r.external_requests


def test_unlock_boundary(app, db, caplog):
    code = app.state.unlock_code
    for h in [{"Origin": "https://foreign.invalid"}, {"Host": "foreign.invalid"}]:
        assert call(app, "/unlock", {"code": code}, h).status_code == 403
    locked = call(app, "/api/review")
    assert (
        locked.status_code == 403 and locked.headers.get("cache-control") == "no-store"
    )
    old = app.state.owner_session
    response = call(app, "/unlock", {"code": code})
    assert response.status_code == 204 and app.state.owner_session != old
    assert (
        "httponly" in response.headers["set-cookie"].lower()
        and "samesite=strict" in response.headers["set-cookie"].lower()
    )
    assert call(app, "/unlock", {"code": code}).status_code == 403
    restarted = create_app(db)
    assert (
        call(
            restarted,
            "/api/review",
            headers={"Cookie": response.headers["set-cookie"].split(";")[0]},
        ).status_code
        == 403
    )
    restarted.state.unlock_until = 0
    assert (
        call(restarted, "/unlock", {"code": restarted.state.unlock_code}).status_code
        == 403
    )
    assert code not in caplog.text and app.state.owner_session not in caplog.text


def test_strict_private_boundary(app):
    headers = login(app)
    for data in [draft() | {"private-detail": 1}, draft() | {"expected_revision": "0"}]:
        response = call(app, "/api/onboard", data, headers)
        assert response.status_code == 422 and "private-detail" not in response.text
        assert response.headers["cache-control"] == "no-store"
    policy = draft()
    policy["mandate"]["monthly_target_aud"] = 12
    assert call(app, "/api/onboard", policy, headers).status_code == 422
    assert (
        call(
            app, "/api/previews", headers=headers, raw=b"x" * (9 * 1024**2)
        ).status_code
        == 413
    )
    assert (
        call(
            app, "/api/onboard", draft(), headers | {"X-CSRF-Token": "bad"}
        ).status_code
        == 403
    )
    assert call(app, "/api/review?scope=wrong", headers=headers).status_code == 400
    assert (
        call(
            app,
            "/api/previews",
            upload(str(uuid4()), str(uuid4()), 0, []) | {"original": "/private/path"},
            headers,
        ).status_code
        == 422
    )


@pytest.mark.parametrize("route", ["review", "report"])
def test_dashboard_omits_private_account_keys(app, route):
    headers = login(app)
    policy = draft()
    assert call(app, "/api/onboard", policy, headers).status_code == 200
    response = call(app, f"/api/{route}", headers=headers)
    accounts = response.json()["policy"]["accounts"]
    assert {a["id"] for a in accounts} == {a["id"] for a in policy["accounts"]}
    assert "private_key" not in response.text
    assert all(a["private_key"] not in response.text for a in policy["accounts"])


def test_dashboard_preserves_fixed_decimal_strings(app):
    headers = login(app)
    policy = draft()
    policy["mandate"]["monthly_target_aud"] = "0.00000010"
    assert call(app, "/api/onboard", policy, headers).status_code == 200
    dashboard = call(app, "/api/review", headers=headers).json()
    assert dashboard["review"]["budget"]["target"] == "0.00000010"
    assert dashboard["policy"]["mandate"]["monthly_target_aud"] == "0.00000010"


def test_rejected_documents_count_only_latest_preview_per_capture(app):
    headers = login(app)
    policy = draft()
    assert call(app, "/api/onboard", policy, headers).json()["revision"] == 1
    source = upload(policy["owner_id"], policy["accounts"][0]["id"], 1, [])
    source["canonical"] += "broken\nalso broken\n"
    first = call(app, "/api/previews", source, headers).json()
    assert call(app, "/api/review", headers=headers).json()["rejected_documents"] == 1
    policy["expected_revision"] = 1
    assert call(app, "/api/onboard", policy, headers).json()["revision"] == 2
    source["expected_revision"] = 2
    latest = call(app, "/api/previews", source, headers).json()
    assert latest["capture_id"] == first["capture_id"] and latest["id"] != first["id"]
    assert call(app, "/api/review", headers=headers).json()["rejected_documents"] == 1


def test_preview_refresh_keeps_history_and_approval_consistent(app):
    headers = login(app)
    policy = draft()
    owner = policy["owner_id"]
    account = policy["accounts"][0]["id"]
    assert call(app, "/api/onboard", policy, headers).json()["revision"] == 1
    source = upload(owner, account, 1, [("deposit", "2024-01-06", "100")])
    scope = source["scope"]
    assert (
        call(
            app,
            "/api/previews",
            source | {"scope": scope | {"original": "/private/path"}},
            headers,
        ).status_code
        == 422
    )
    preview = call(app, "/api/previews", source, headers).json()
    decision = {
        "expected_revision": 1,
        "owner_id": owner,
        "account_id": account,
        "action": "acknowledge",
        "reason": "check again",
        "starts_at": START,
        "ends_at": END,
    }
    assert call(app, "/api/resolutions", decision, headers).json()["revision"] == 2
    stale = {"expected_revision": 2, "preview_id": preview["id"]}
    assert call(app, "/api/approvals", stale, headers).status_code == 409
    fresh = call(
        app, "/api/previews", source | {"expected_revision": 2}, headers
    ).json()
    assert fresh["id"] != preview["id"]
    assert (
        call(
            app, "/api/approvals", stale | {"preview_id": fresh["id"]}, headers
        ).status_code
        == 200
    )
    rows = call(app, "/api/history", headers=headers).json()
    assert len(rows) == 1 and rows[0]["posted_revision"] == 4
    detail = call(app, "/api/evidence/" + rows[0]["id"], headers=headers).json()
    assert detail["versions"][0]["revision"] == 4


def test_marks_and_costs_are_exact_and_revision_fenced(app, db, tmp_path):
    headers = login(app)
    assert call(app, "/api/onboard", draft(), headers).status_code == 200
    raw = b"synthetic FX"
    mark = {
        "source": "synthetic",
        "licence": "fixture",
        "locator": "line:1",
        "digest": sha256(raw).hexdigest(),
        "effective_at": START,
        "available_at": START,
        "valid_until": END,
        "kind": "fx",
        "currency": "USD",
        "aud_per_unit": "1.45",
    }
    marks = {
        "marks": [mark],
        "expected_revision": 1,
        "original": base64.b64encode(raw).decode(),
    }
    assert (
        call(app, "/api/marks", marks | {"original": "YWJj"}, headers).status_code
        == 422
    )
    assert (
        call(
            app, "/api/marks", marks | {"retain_until": "2020-01-01"}, headers
        ).status_code
        == 422
    )
    assert not db.execute("SELECT * FROM blob").fetchall()
    assert not (tmp_path / "evidence" / mark["digest"]).exists()
    assert call(app, "/api/marks", marks, headers).json()["revision"] == 2
    assert call(app, "/api/marks", marks, headers).status_code == 409
    spend = {
        "obligation_id": str(uuid4()),
        "charged_on": datetime.now(UTC).date().isoformat(),
        "category": "service",
        "provider": "synthetic",
        "status": "estimate",
        "currency": "AUD",
        "amount": "1.23",
        "tax": "0.10",
        "price_version": "synthetic",
    }
    charge = {"expected_revision": 2, "spend": spend}
    assert call(app, "/api/spend", charge, headers).json()["revision"] == 3
    assert call(app, "/api/spend", charge, headers).status_code == 409
    cost = call(app, "/api/review", headers=headers).json()["review"]["budget"][
        "service"
    ]
    assert cost["projected"] == "1.33"


def browser_server():
    """Private parent pipe only; no secret in arguments, URLs or server logs."""
    import threading

    import uvicorn

    params = {
        "host": "127.0.0.1",
        "hostaddr": "127.0.0.1",
        "port": int(os.environ["DESK_TEST_PORT"]),
        "user": "desk_test",
        "password": os.environ["DESK_TEST_PASSWORD"],
        "autocommit": True,
    }
    database = "browser_" + uuid4().hex
    with (
        psycopg.connect(**params, dbname="desk_test") as admin,
        tempfile.TemporaryDirectory() as tmp,
    ):
        ident = sql.Identifier(database)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        try:
            root = Path(tmp)
            os.environ["DESK_EXPORT_ROOT"] = str(root / "exports")
            os.environ["DESK_EVIDENCE_ROOT"] = str(root / "evidence")
            with (
                psycopg.connect(**params, dbname=database) as db,
                socket.socket() as listener,
            ):
                migrate(db)
                app = synthetic_app(db, root)
                listener.bind(("127.0.0.1", 0))
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        proxy_headers=False,
                        access_log=False,
                        log_config=None,
                        ws="none",
                    )
                )

                def pipe():
                    import time

                    while not server.started:
                        time.sleep(0.02)
                    print(
                        json.dumps(
                            [
                                listener.getsockname()[1],
                                app.state.unlock_code,
                            ]
                        ),
                        flush=True,
                    )
                    sys.stdin.readline()
                    server.should_exit = True

                threading.Thread(target=pipe, daemon=True).start()
                server.run(sockets=[listener])
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(ident))


def test_latest_export_and_server_timed_review(app, tmp_path):
    headers = login(app)
    policy = draft()
    assert call(app, "/api/onboard", policy, headers).status_code == 200
    latest = call(app, "/api/review", headers=headers).json()
    report = {"expected_revision": latest["revision"], "digest": latest["digest"]}
    export = report | {"fy": "2024-25"}
    response = call(app, "/api/exports", export, headers)
    assert response.status_code == 200
    result = response.json()
    manifest = verify_bundle(
        tmp_path / "exports" / result["bundle_id"],
        UUID(policy["owner_id"]),
        export["fy"],
    )
    assert manifest.content_id == result["manifest"]["content_id"]
    item = latest["review"]["items"][0]
    until = datetime.now(UTC) + timedelta(days=1)
    entry = {
        "digest": latest["digest"],
        "minutes": 7,
        "actions": [
            {"key": item["key"], "action": "defer", "until": until.isoformat()}
        ],
    }
    save = {"expected_revision": latest["revision"], "entry": entry}
    assert (
        call(
            app, "/api/reviews", save | {"entry": entry | {"digest": "0" * 64}}, headers
        ).status_code
        == 409
    )
    assert (
        call(
            app,
            "/api/reviews",
            save | {"entry": entry | {"reviewed_at": until.isoformat()}},
            headers,
        ).status_code
        == 422
    )
    before = datetime.now(UTC)
    assert call(app, "/api/reviews", save, headers).status_code == 200
    after = datetime.now(UTC)
    current = call(app, "/api/review", headers=headers).json()["review"]
    assert (
        before <= datetime.fromisoformat(current["last_review"]["reviewed_at"]) <= after
    )
    deferred = next(i for i in current["items"] if i["key"] == item["key"])
    assert (
        deferred["action"] == "defer"
        and datetime.fromisoformat(deferred["until"]) == until
    )
    assert not current["all_clear"]
    assert call(app, "/api/reviews", save, headers).status_code == 409
    assert call(app, "/api/exports", export, headers).status_code == 409


@pytest.mark.parametrize("change", ["disappeared", "expired", "unrelated"])
def test_review_targets_checked_at_save_even_for_historical_entry(app, db, change):
    headers = login(app)
    assert call(app, "/api/onboard", draft(), headers).status_code == 200
    report = call(app, "/api/review", headers=headers | {"X-Desk-As-Of": END}).json()
    item = next(i for i in report["review"]["items"] if i["kind"] == "failed_import")
    action = {"key": item["key"], "action": "dismiss"}
    if change == "disappeared":
        db.execute("DELETE FROM job WHERE status='failed'")
    elif change == "expired":
        action.update(action="defer", until="2025-01-02T00:00:00Z")
    else:
        db.execute("INSERT INTO job(work_key) VALUES ('unrelated')")
    entry = {
        "digest": report["digest"],
        "minutes": 1,
        "reviewed_at": END,
        "actions": [action],
    }
    response = call(
        app,
        "/api/reviews",
        {"expected_revision": report["revision"], "entry": entry},
        headers,
    )
    if change == "unrelated":
        assert response.status_code == 200
        assert db.execute("SELECT reviewed_at FROM review_session").fetchone()[
            0
        ] == datetime.fromisoformat(END)
        assert db.execute("SELECT count(*) FROM review_action").fetchone()[0] == 1
    else:
        assert response.status_code == 409
        assert db.execute("SELECT revision FROM owner").fetchone() == (
            report["revision"],
        )
        assert not db.execute("SELECT * FROM report_review").fetchall()


def test_expired_previous_deferral_is_not_silently_overwritten(app, monkeypatch):
    from desk import routes

    headers = login(app)
    assert call(app, "/api/onboard", draft(), headers).status_code == 200
    latest = call(app, "/api/review", headers=headers).json()
    key = latest["review"]["items"][0]["key"]
    deadline = datetime.now(UTC) + timedelta(hours=1)
    entry = {
        "digest": latest["digest"],
        "minutes": 1,
        "actions": [{"key": key, "action": "defer", "until": deadline.isoformat()}],
    }
    assert (
        call(
            app,
            "/api/reviews",
            {"expected_revision": latest["revision"], "entry": entry},
            headers,
        ).status_code
        == 200
    )
    seen = call(app, "/api/review", headers=headers).json()

    class Later(datetime):
        @classmethod
        def now(cls, tz):
            return deadline.astimezone(tz)

    monkeypatch.setattr(routes, "datetime", Later)
    change = {
        "expected_revision": seen["revision"],
        "observed_at": seen["review"]["now"],
        "entry": {
            "digest": seen["digest"],
            "minutes": 2,
            "actions": [{"key": key, "action": "dismiss"}],
        },
    }
    assert call(app, "/api/reviews", change, headers).status_code == 409


def test_http_retention_and_atomic_approval(app, db, monkeypatch):
    from desk import journal

    headers = login(app)
    policy = draft()
    assert call(app, "/api/onboard", policy, headers).status_code == 200
    utc = db.execute("SELECT now() AT TIME ZONE 'UTC'").fetchone()[0]
    if utc.hour < 10:
        db.execute("SET TIME ZONE 'Pacific/Pago_Pago'")
    else:
        db.execute("SET TIME ZONE 'Pacific/Kiritimati'")
    local = db.execute("SELECT CURRENT_DATE").fetchone()[0]
    assert local != utc.date()
    data = upload(
        policy["owner_id"],
        policy["accounts"][0]["id"],
        1,
        [("deposit", "2024-01-06", "100")],
    )
    data["scope"]["retain_until"] = min(local, utc.date()).isoformat()
    response = call(app, "/api/previews", data, headers)
    if local < utc.date():
        assert response.status_code == 422
        data["scope"]["retain_until"] = utc.date().isoformat()
        response = call(app, "/api/previews", data, headers)
    assert response.status_code == 200
    approval = {"expected_revision": 1, "preview_id": response.json()["id"]}

    def fail(*args):
        raise ValueError("synthetic post failure")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "post", fail)
        assert call(app, "/api/approvals", approval, headers).status_code == 422
    assert not db.execute("SELECT * FROM import_approval").fetchall()
    assert db.execute("SELECT revision FROM owner").fetchone() == (1,)
    assert call(app, "/api/approvals", approval, headers).json()["revision"] == 3
    assert db.execute(
        "SELECT count(*) FROM job WHERE work_key LIKE 'journal:%' AND status='succeeded'"
    ).fetchone() == (1,)
    assert db.execute(
        "SELECT count(*) FROM job WHERE work_key LIKE 'import:%' AND status='queued'"
    ).fetchone() == (0,)
    row = call(app, "/api/history", headers=headers).json()[0]
    assert call(app, "/api/evidence/" + row["id"], headers=headers).json()["available"]


@pytest.mark.parametrize(
    "bad",
    [
        "unset-evidence",
        "unset-export",
        "missing",
        "nested",
        "alias",
        "symlink",
        "public",
        "read-only",
    ],
)
def test_launcher_rejects_invalid_storage_before_unlock(tmp_path, bad):
    evidence = tmp_path / "private-evidence"
    exports = tmp_path / "private-export"
    evidence.mkdir(mode=0o700)
    if bad == "nested":
        exports = evidence / "exports"
    if bad == "alias":
        exports = evidence
    elif bad == "symlink":
        actual = tmp_path / "private"
        actual.mkdir(mode=0o700)
        (actual / "exports").mkdir(mode=0o700)
        exports.symlink_to(actual, target_is_directory=True)
        exports /= "exports"
    elif bad != "missing":
        exports.mkdir(mode=0o700)
    if bad == "public":
        evidence.chmod(0o755)
    if bad == "read-only":
        exports.chmod(0o500)
    env = {"DESK_EVIDENCE_ROOT": str(evidence), "DESK_EXPORT_ROOT": str(exports)}
    if bad.startswith("unset-"):
        env.pop("DESK_" + bad.split("-")[1].upper() + "_ROOT")
    run = subprocess.run(
        [sys.executable, "-m", "desk.app"],
        check=False,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert run.returncode and not run.stdout
    assert (
        run.stderr.strip()
        == "Check DESK_EVIDENCE_ROOT and DESK_EXPORT_ROOT before launch"
    )


@pytest.mark.parametrize(
    "fault", ["database", "evidence", "export", "publication", "unsupported"]
)
def test_local_failures_do_not_look_like_invalid_fields_or_leak_paths(
    app, db, tmp_path, monkeypatch, fault
):
    from desk import exchange

    headers = login(app)
    policy = draft()
    assert call(app, "/api/onboard", policy, headers).status_code == 200
    latest = call(app, "/api/review", headers=headers).json()
    export = {
        "expected_revision": latest["revision"],
        "digest": latest["digest"],
        "fy": "2024-25",
    }
    if fault == "database":
        db.close()
        result = call(app, "/api/review", headers=headers)
    elif fault == "evidence":
        (tmp_path / "evidence").chmod(0o755)
        data = upload(
            policy["owner_id"],
            policy["accounts"][0]["id"],
            1,
            [("deposit", "2024-01-06", "10")],
        )
        result = call(app, "/api/previews", data, headers)
    else:
        if fault == "publication":

            def fail(*args):
                raise OSError("private-path")

            monkeypatch.setattr(exchange, "_publish", fail)
        elif fault == "unsupported":
            monkeypatch.setattr(
                exchange, "sys", SimpleNamespace(platform="unsupported")
            )
        else:
            (tmp_path / "exports").chmod(0o755)
        result = call(app, "/api/exports", export, headers)
    assert result.status_code == 503
    assert result.json() == {
        "detail": "Check private storage and the local database; reload before retrying"
    }
    assert result.headers["cache-control"] == "no-store"


if __name__ == "__main__":
    browser_server()
