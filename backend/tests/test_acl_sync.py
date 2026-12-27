"""Step 1.6a: tools/revocation/acl_sync.py, the program that keeps the broker's allow-list in step
with the device registry. Every safety rule in its docstring has a test here."""

import importlib.util
import json
import os
import secrets
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.models.device import Device, DeviceCertificate, DeviceStatus

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "acl_sync", REPO / "tools" / "revocation" / "acl_sync.py"
)
assert _spec and _spec.loader
acl_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acl_sync)


def serials(n: int, start: int = 1) -> list[str]:
    return [f"STG-{i:06d}" for i in range(start, start + n)]


# ── building the file ────────────────────────────────────────────────────────
def test_each_board_gets_exactly_its_own_topics_and_nothing_else():
    out = acl_sync.render_acl(["STG-000002", "STG-000001"], "staging")
    rules = [line for line in out.splitlines() if line and not line.startswith("#")]
    assert rules == [
        "user STG-000001",
        "topic readwrite sg/STG-000001/#",
        "user STG-000002",
        "topic readwrite sg/STG-000002/#",
    ]
    assert "pattern" not in out  # no wildcard rule that could admit a stranger


def test_the_file_is_the_same_every_time_for_the_same_boards():
    a = acl_sync.render_acl(["STG-000002", "STG-000001", "STG-000001"], "staging")
    b = acl_sync.render_acl(["STG-000001", "STG-000002"], "staging")
    assert a == b  # sorted and de-duplicated, with no timestamp: "unchanged" can be detected


def test_nobody_is_listed_when_no_board_qualifies():
    out = acl_sync.render_acl([], "staging")
    assert [line for line in out.splitlines() if line and not line.startswith("#")] == []


@pytest.mark.parametrize(
    "bad",
    [
        "STG-000001\ntopic readwrite #",  # a line smuggled into the file
        "STG-000001\r\nuser admin",
        "STG-000001 ",
        " STG-000001",
        "stg-000001",
        "STG-00001",
        "STG-0000011",
        "STG-000001#",
        "AGS-000001",  # a production serial on staging
        "esp-001",  # an old prototype id
        "",
        "#",
        "+",
    ],
)
def test_a_serial_that_is_not_exactly_right_is_never_written(bad):
    out = acl_sync.render_acl(["STG-000009", bad], "staging")
    rules = [line for line in out.splitlines() if line and not line.startswith("#")]
    assert rules == ["user STG-000009", "topic readwrite sg/STG-000009/#"]  # nothing else got in


def test_production_and_staging_serials_never_mix():
    assert "user AGS-000001" in acl_sync.render_acl(["AGS-000001"], "production")
    assert "AGS-000001" not in acl_sync.render_acl(["AGS-000001"], "staging")
    assert "STG-000001" not in acl_sync.render_acl(["STG-000001"], "production")


# ── the database question, run against a real database ───────────────────────
def _add(db, serial, status, certs):
    device = Device(serial=serial, hardware_revision="A", status=status.value)
    db.add(device)
    db.flush()
    now = datetime.now(UTC)
    for index, (purpose, revoked, days_left) in enumerate(certs):
        db.add(
            DeviceCertificate(
                device_id=device.id,
                purpose=purpose,
                cert_serial=f"{index:02x}",
                fingerprint_sha256=os.urandom(32).hex(),
                not_before=now - timedelta(days=400),
                not_after=now + timedelta(days=days_left),
                revoked_at=now if revoked else None,
            )
        )
    db.flush()


def _listed(db) -> list[str]:
    return [row[0] for row in db.execute(text(acl_sync.SQL))]


def test_the_database_question_admits_exactly_the_right_boards(db):
    live = ("operating", False, 100)
    _add(db, "STG-000001", DeviceStatus.ACTIVE, [live])
    _add(db, "STG-000002", DeviceStatus.UNCLAIMED, [live, ("birth", False, 900)])
    _add(db, "STG-000003", DeviceStatus.MANUFACTURED, [live])  # not released yet
    _add(db, "STG-000004", DeviceStatus.STOLEN, [live])  # blocked
    _add(db, "STG-000005", DeviceStatus.RETIRED, [live])
    _add(db, "STG-000006", DeviceStatus.ACTIVE, [("operating", True, 100)])  # revoked
    _add(db, "STG-000007", DeviceStatus.ACTIVE, [("operating", False, -1)])  # expired
    _add(db, "STG-000008", DeviceStatus.ACTIVE, [("birth", False, 900)])  # birth only
    _add(db, "STG-000009", DeviceStatus.ACTIVE, [])  # no certificate
    # renewal overlap: an old revoked one and a new live one: listed once, not twice
    _add(db, "STG-000010", DeviceStatus.ACTIVE, [("operating", True, 100), live, live])
    assert _listed(db) == ["STG-000001", "STG-000002", "STG-000010"]


# ── the guard against a mass lockout ─────────────────────────────────────────
def test_a_normal_change_is_allowed():
    acl_sync.check_shrink(100, 99, allow_shrink=False)
    acl_sync.check_shrink(100, 51, allow_shrink=False)
    acl_sync.check_shrink(100, 500, allow_shrink=False)


def test_a_sudden_collapse_is_refused_unless_asked_for():
    with pytest.raises(acl_sync.Refused):
        acl_sync.check_shrink(100, 40, allow_shrink=False)
    with pytest.raises(acl_sync.Refused):
        acl_sync.check_shrink(10, 0, allow_shrink=False)
    acl_sync.check_shrink(100, 40, allow_shrink=True)


def test_a_small_fleet_is_not_blocked_by_the_guard():
    acl_sync.check_shrink(9, 0, allow_shrink=False)  # a handful of test boards


# ── one run of the whole thing ───────────────────────────────────────────────
class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.acl = tmp_path / "acl-devices"
        self.state = tmp_path / "state" / "acl-sync.json"
        self.state.parent.mkdir()
        self.rows: list[str] = []
        self.reloads = 0
        self.fail_reload = False
        self.fail_fetch = False
        self.logs: list[str] = []

    def fetch(self) -> list[str]:
        if self.fail_fetch:
            raise ConnectionError("database is down")
        return list(self.rows)

    def reload(self) -> None:
        if self.fail_reload:
            raise RuntimeError("systemctl failed")
        self.reloads += 1

    def run(self, **kw):
        options = {
            "env": "staging",
            "acl_path": self.acl,
            "state_path": self.state,
            "reload": self.reload,
            "owner": None,
            "log": self.logs.append,
        }
        options.update(kw)
        return acl_sync.run_sync(self.fetch, **options)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_the_first_run_writes_the_file_and_tells_the_broker(rig):
    rig.rows = serials(2)
    assert rig.run() == "updated"
    assert acl_sync.listed_serials(rig.acl.read_text()) == set(serials(2))
    assert rig.reloads == 1


def test_the_file_is_private_to_the_broker(rig):
    rig.rows = serials(1)
    rig.run()
    assert stat.S_IMODE(rig.acl.stat().st_mode) == 0o640


def test_nothing_changes_and_nobody_is_signalled_when_nothing_changed(rig):
    rig.rows = serials(2)
    rig.run()
    before = rig.acl.stat().st_mtime_ns
    assert rig.run() == "unchanged"
    assert rig.reloads == 1 and rig.acl.stat().st_mtime_ns == before


def test_a_revoked_board_disappears_and_the_broker_is_signalled_again(rig):
    rig.rows = serials(3)
    rig.run()
    rig.rows = serials(3)[:2]  # the third was revoked
    assert rig.run(allow_shrink=True) == "updated"
    assert acl_sync.listed_serials(rig.acl.read_text()) == set(serials(2))
    assert rig.reloads == 2


def test_when_the_database_is_down_the_old_file_stays(rig):
    rig.rows = serials(3)
    rig.run()
    saved = rig.acl.read_text()
    rig.fail_fetch = True
    with pytest.raises(acl_sync.SyncError, match="old file kept"):
        rig.run()
    assert rig.acl.read_text() == saved and rig.reloads == 1


def test_a_collapsing_list_is_refused_and_the_old_file_stays(rig):
    rig.rows = serials(20)
    rig.run()
    saved = rig.acl.read_text()
    rig.rows = serials(3)  # e.g. a wrong database, or a bad deploy
    with pytest.raises(acl_sync.Refused):
        rig.run()
    assert rig.acl.read_text() == saved and rig.reloads == 1
    assert rig.run(allow_shrink=True) == "updated"  # the operator can still insist


def test_if_the_broker_could_not_be_told_the_next_run_tells_it(rig):
    rig.rows = serials(2)
    rig.fail_reload = True
    with pytest.raises(acl_sync.SyncError, match="could not be told"):
        rig.run()
    assert rig.acl.exists()  # the file was written...
    rig.fail_reload = False
    assert rig.run() == "unchanged"  # ...nothing to rewrite...
    assert rig.reloads == 1  # ...but the broker is told now


def test_a_dry_run_changes_nothing(rig):
    rig.rows = serials(2)
    assert rig.run(dry_run=True) == "dry-run"
    assert not rig.acl.exists() and not rig.state.exists() and rig.reloads == 0
    assert "would be listed" in rig.logs[-1]


def test_a_bad_serial_is_skipped_loudly_and_the_good_ones_still_work(rig):
    rig.rows = [*serials(2), "esp-001", "STG-000009\ntopic readwrite #"]
    rig.run()
    assert acl_sync.listed_serials(rig.acl.read_text()) == set(serials(2))
    assert any("WARNING skipped 2" in line for line in rig.logs)


def test_a_permanently_bad_row_is_reported_once_not_every_run(rig):
    rig.rows = [*serials(1), "esp-001"]
    rig.run()
    rig.run()
    rig.run()
    assert sum("WARNING skipped" in line for line in rig.logs) == 1
    rig.rows = [*serials(1), "esp-001", "esp-002"]  # a NEW problem is reported again
    rig.run()
    assert sum("WARNING skipped" in line for line in rig.logs) == 2


def test_no_half_written_or_temporary_files_are_left_behind(rig, monkeypatch, tmp_path):
    rig.rows = serials(2)
    rig.run()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".acl-sync-")] == []

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(acl_sync.os, "replace", explode)
    rig.rows = serials(3)
    with pytest.raises(OSError):
        rig.run()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".acl-sync-")] == []
    assert acl_sync.count_boards(rig.acl.read_text()) == 2  # the old file is intact


def test_the_bookkeeping_file_records_the_last_good_run(rig):
    rig.rows = serials(2)
    moment = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    rig.run(now=moment)
    state = json.loads(rig.state.read_text())
    assert state["ok_at"] == moment.isoformat() and state["boards"] == "2"
    rig.run(now=moment + timedelta(seconds=15))  # an unchanged run still proves it is alive
    assert json.loads(rig.state.read_text())["ok_at"] != state["ok_at"]


def test_no_reload_mode_is_for_the_very_first_setup(rig):
    rig.rows = serials(1)
    assert rig.run(reload=None) == "updated" and rig.reloads == 0


def test_the_old_static_pattern_file_is_replaced_by_the_first_run(rig):
    rig.acl.write_text("pattern readwrite sg/%u/#\n")  # what staging has before 1.6a
    rig.rows = serials(1)
    rig.run()
    assert "pattern" not in rig.acl.read_text()


# ── the command line ─────────────────────────────────────────────────────────
def test_the_command_needs_the_database_address(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ACL_SYNC_DATABASE_URL", raising=False)
    code = acl_sync.main(
        ["--env", "staging", "--acl", str(tmp_path / "a"), "--state", str(tmp_path / "s"),
         "--no-reload"]
    )  # fmt: skip
    assert code == 1 and "ACL_SYNC_DATABASE_URL" in capsys.readouterr().err


def test_the_command_refuses_to_run_without_a_unit_or_no_reload(tmp_path):
    with pytest.raises(SystemExit):
        acl_sync.main(
            ["--env", "staging", "--acl", str(tmp_path / "a"), "--state", str(tmp_path / "s")]
        )


def test_the_command_end_to_end_with_a_fake_database(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ACL_SYNC_DATABASE_URL", "postgresql://reader@localhost/db")
    monkeypatch.setattr(acl_sync, "fetch_from_database", lambda url: serials(2))
    monkeypatch.setattr(acl_sync, "reload_broker", lambda unit: None)
    args = [
        "--env", "staging", "--acl", str(tmp_path / "acl"), "--state", str(tmp_path / "st" / "s.json"),
        "--unit", "mosquitto-staging", "--owner", "",
    ]  # fmt: skip
    assert acl_sync.main(args) == 0
    assert acl_sync.count_boards((tmp_path / "acl").read_text()) == 2
    # a refused run exits 2 and leaves the file alone
    monkeypatch.setattr(acl_sync, "fetch_from_database", lambda url: [])
    (tmp_path / "acl").write_text(acl_sync.render_acl(serials(20), "staging"))
    assert acl_sync.main(args) == 2
    assert acl_sync.count_boards((tmp_path / "acl").read_text()) == 20
    # a database failure exits 1
    monkeypatch.setattr(
        acl_sync, "fetch_from_database", lambda url: (_ for _ in ()).throw(OSError("down"))
    )
    assert acl_sync.main(args) == 1
    assert "database address" not in capsys.readouterr().err  # and the address is never printed


def test_the_secret_database_address_is_never_printed(monkeypatch, tmp_path, capsys):
    password = secrets.token_hex(8)  # built at run time: no password-like literal in the source
    monkeypatch.setenv("ACL_SYNC_DATABASE_URL", f"postgresql://acl:{password}@localhost/db")

    def boom(url):
        raise ConnectionError(f"could not connect using {url}")

    monkeypatch.setattr(acl_sync, "fetch_from_database", boom)
    args = ["--env", "staging", "--acl", str(tmp_path / "a"), "--state", str(tmp_path / "s.json"),
            "--no-reload", "--owner", ""]  # fmt: skip
    assert acl_sync.main(args) == 1
    captured = capsys.readouterr()
    assert password not in captured.out + captured.err


# ── the deployment files agree with each other ───────────────────────────────
def _unit_arg(text: str, flag: str) -> str:
    return text.split(f"{flag} ", 1)[1].split()[0]


@pytest.mark.parametrize(
    ("folder", "env", "conf", "broker_unit"),
    [
        ("staging", "staging", "mosquitto-staging.conf", "mosquitto-staging"),
        ("production", "production", "mosquitto-vigilx.conf", "mosquitto"),
    ],
)
def test_the_sync_unit_writes_the_file_the_broker_reads(folder, env, conf, broker_unit):
    service = (REPO / "deploy" / folder / "vigilx-acl-sync.service").read_text()
    config = (REPO / "deploy" / folder / conf).read_text()
    acl_line = next(
        line for line in config.splitlines() if line.startswith("acl_file ") and "devices" in line
    )
    assert _unit_arg(service, "--acl") == acl_line.split()[1]  # same file on both sides
    assert _unit_arg(service, "--env") == env
    assert _unit_arg(service, "--unit") == broker_unit
    assert " -I " in service  # isolated mode: no outside code can slip in as root
    assert "/usr/local/sbin/vigilx-acl-sync" in service  # a root-owned copy, not the repository
    assert "EnvironmentFile=/etc/" in service  # the database address lives outside git
    assert f"ReadWritePaths={_unit_arg(service, '--acl').rsplit('/', 1)[0]}" in service


@pytest.mark.parametrize("folder", ["staging", "production"])
def test_the_timer_runs_often_and_never_overlaps(folder):
    timer = (REPO / "deploy" / folder / "vigilx-acl-sync.timer").read_text()
    assert "OnUnitInactiveSec=15" in timer  # counted from the END of a run: runs cannot overlap
    assert "OnBootSec=" in timer and "WantedBy=timers.target" in timer


def test_no_secret_looking_value_is_in_the_unit_files():
    for folder in ("staging", "production"):
        text = (REPO / "deploy" / folder / "vigilx-acl-sync.service").read_text()
        assert "postgresql://" not in text and "password" not in text.lower()
