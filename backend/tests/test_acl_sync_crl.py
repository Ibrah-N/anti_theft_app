"""Step 1.6b: the sync program installs the signed revocation list (and only a good one)."""

import datetime as dt
import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "pki"))
import crl  # noqa: E402
import pki  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "acl_sync_crl_under_test", REPO / "tools" / "revocation" / "acl_sync.py"
)
assert _spec and _spec.loader
acl_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acl_sync)

DAY = dt.timedelta(days=1)
NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


class Tree:
    """One operating tree (root + issuing CA), like generation 1 or 2."""

    def __init__(self, generation: int = 1) -> None:
        root_key = pki.new_private_key()
        self.root = pki.create_root("staging", root_key, pki.Purpose.OPERATING)
        self.key = pki.new_private_key()
        self.ca = pki.create_issuing(
            "staging", pki.Purpose.OPERATING, self.key, self.root, root_key, generation=generation
        )

    def pem(self) -> bytes:
        return b"".join(c.public_bytes(serialization.Encoding.PEM) for c in (self.root, self.ca))

    def sign(self, serials=(), *, at=None, **kw) -> str:
        entries = [crl.RevokedEntry(s, NOW - DAY) for s in serials]
        return crl.build_crl(self.ca, self.key, entries, now=at or NOW, **kw).decode()


class Rig:
    def __init__(self, tmp_path: Path, *trees: Tree) -> None:
        self.trees = trees
        self.acl = tmp_path / "acl-devices"
        self.crl_path = tmp_path / "crl.pem"
        self.trust = tmp_path / "operating-trust.pem"
        self.trust.write_bytes(b"".join(t.pem() for t in trees))
        self.state = tmp_path / "state" / "s.json"
        self.state.parent.mkdir()
        self.stored: list[str] = []
        self.fail_fetch = False
        self.reloads = 0
        self.logs: list[str] = []

    def fetch_crls(self) -> list[str]:
        if self.fail_fetch:
            raise ConnectionError("database is down")
        return list(self.stored)

    def run(self, boards=("STG-000001",), now=None):
        job = acl_sync.CrlJob(self.fetch_crls, self.trust, self.crl_path)
        return acl_sync.run_sync(
            lambda: list(boards),
            env="staging",
            acl_path=self.acl,
            state_path=self.state,
            reload=self._reload,
            owner=None,
            log=self.logs.append,
            now=now or NOW,
            crl=job,
        )

    def _reload(self):
        self.reloads += 1

    def installed_numbers(self) -> list[int]:
        text = self.crl_path.read_text()
        return [
            x509.load_pem_x509_crl(b.encode())
            .extensions.get_extension_for_class(x509.CRLNumber)
            .value.crl_number
            for b in (acl_sync._CRL_BEGIN + p for p in text.split(acl_sync._CRL_BEGIN)[1:])
        ]


@pytest.fixture(scope="module")
def g1() -> Tree:
    return Tree(1)


@pytest.fixture(scope="module")
def g2() -> Tree:
    return Tree(2)


@pytest.fixture
def rig(tmp_path, g1) -> Rig:
    return Rig(tmp_path, g1)


def test_a_good_list_is_installed_private_to_the_broker_and_signalled_once(rig, g1):
    rig.stored = [g1.sign([0xABC])]
    assert rig.run() == "updated"
    assert rig.installed_numbers() == [crl.new_crl_number(NOW)]
    assert stat.S_IMODE(rig.crl_path.stat().st_mode) == 0o640
    assert rig.reloads == 1  # the allow-list and the list changed together: ONE signal


def test_nothing_changes_when_nothing_changed(rig, g1):
    rig.stored = [g1.sign()]
    rig.run()
    before = rig.crl_path.stat().st_mtime_ns
    assert rig.run() == "unchanged"
    assert rig.crl_path.stat().st_mtime_ns == before and rig.reloads == 1


def test_a_newer_list_replaces_the_old_one_and_the_broker_is_signalled(rig, g1):
    rig.stored = [g1.sign([1], number=100)]
    rig.run()
    rig.stored = [g1.sign([1, 2], number=200)]
    assert rig.run() == "updated"
    assert rig.installed_numbers() == [200] and rig.reloads == 2


def test_with_several_lists_stored_only_the_newest_valid_one_is_used(rig, g1):
    rig.stored = [g1.sign([], number=1), g1.sign([1, 2, 3], number=3), g1.sign([1], number=2)]
    rig.run()
    assert rig.installed_numbers() == [3]


def test_no_list_at_all_keeps_the_old_file_and_fails_loudly_but_the_allow_list_still_updates(
    rig, g1
):
    rig.stored = [g1.sign([], number=5)]
    rig.run(boards=["STG-000001"])
    good_crl = rig.crl_path.read_text()
    rig.stored = []
    with pytest.raises(acl_sync.SyncError, match="no valid revocation list"):
        rig.run(boards=["STG-000001", "STG-000002"])
    assert rig.crl_path.read_text() == good_crl
    assert acl_sync.listed_serials(rig.acl.read_text()) == {"STG-000001", "STG-000002"}


def test_a_forged_list_is_never_installed(rig, g1):
    stranger = Tree(1)  # same name, different key
    rig.stored = [stranger.sign([])]
    with pytest.raises(acl_sync.SyncError, match="signature"):
        rig.run()
    assert not rig.crl_path.exists()


def test_an_expired_list_is_never_installed(rig, g1):
    rig.stored = [g1.sign([], at=NOW - 90 * DAY)]
    with pytest.raises(acl_sync.SyncError, match="expired"):
        rig.run()
    assert not rig.crl_path.exists()


def test_a_list_older_than_the_installed_one_is_refused(rig, g1):
    rig.stored = [g1.sign([1, 2], number=500)]
    rig.run()
    installed = rig.crl_path.read_text()
    rig.stored = [g1.sign([], number=400)]  # fewer cancellations: the replay attack
    with pytest.raises(acl_sync.SyncError, match="OLDER"):
        rig.run()
    assert rig.crl_path.read_text() == installed


def test_a_database_failure_keeps_the_old_list(rig, g1):
    rig.stored = [g1.sign([], number=7)]
    rig.run()
    installed = rig.crl_path.read_text()
    rig.fail_fetch = True
    with pytest.raises(acl_sync.SyncError, match="could not read the lists"):
        rig.run()
    assert rig.crl_path.read_text() == installed


def test_every_issuing_ca_in_the_trust_file_needs_a_list(tmp_path, g1, g2):
    rig = Rig(tmp_path, g1, g2)
    rig.stored = [g1.sign([1])]  # generation 2 has none yet
    with pytest.raises(acl_sync.SyncError, match=r"AGIES Operating CA G2"):
        rig.run()
    assert not rig.crl_path.exists()  # all or nothing
    rig.stored = [g1.sign([1]), g2.sign([])]
    rig.run()
    assert len(rig.installed_numbers()) == 2


def test_a_list_for_one_generation_cannot_stand_in_for_another(tmp_path, g1, g2):
    rig = Rig(tmp_path, g2)
    rig.stored = [g1.sign([])]  # G1's list while only G2 is trusted
    with pytest.raises(acl_sync.SyncError):
        rig.run()


def test_the_trust_file_must_hold_an_issuing_ca(tmp_path, g1):
    rig = Rig(tmp_path, g1)
    rig.trust.write_bytes(g1.root.public_bytes(serialization.Encoding.PEM))
    rig.stored = [g1.sign()]
    with pytest.raises(acl_sync.SyncError, match="no issuing CA"):
        rig.run()


def test_a_missing_trust_file_is_reported(rig, g1):
    rig.trust.unlink()
    rig.stored = [g1.sign()]
    with pytest.raises(acl_sync.SyncError, match="trust file"):
        rig.run()


def test_the_days_left_are_recorded_and_a_shrinking_margin_is_warned_once(rig, g1):
    rig.stored = [g1.sign([], validity_days=40)]  # under 45 days left
    rig.run()
    state = json.loads(rig.state.read_text())
    assert 39 <= float(state["crl_days_left"]) <= 40.1
    assert state["crl_level"] == "warn" and state["crl_numbers"]
    rig.run()
    assert sum("WARNING" in line for line in rig.logs) == 1  # once, not every 15 seconds


def test_a_list_nearly_out_of_time_is_an_error_in_the_log(rig, g1):
    rig.stored = [g1.sign([], validity_days=10)]
    rig.run()
    assert any("ERROR" in line and "days left" in line for line in rig.logs)


def test_a_comfortable_margin_logs_no_warning(rig, g1):
    rig.stored = [g1.sign([])]  # 60 days
    rig.run()
    assert not any("WARNING" in line or "ERROR" in line for line in rig.logs)


def test_the_broker_is_signalled_again_if_the_signal_failed(rig, g1):
    rig.stored = [g1.sign([1], number=9)]
    rig.run()
    sha_before = json.loads(rig.state.read_text())["reloaded_sha256"]
    rig.stored = [g1.sign([1, 2], number=10)]

    def boom():
        raise RuntimeError("systemctl failed")

    rig._reload = boom  # type: ignore[method-assign]
    with pytest.raises(acl_sync.SyncError, match="could not be told"):
        rig.run()
    assert json.loads(rig.state.read_text())["reloaded_sha256"] == sha_before
    rig._reload = Rig._reload.__get__(rig)  # type: ignore[method-assign]
    before = rig.reloads
    rig.run()
    assert rig.reloads == before + 1  # nothing changed on disk, yet it tried again


def test_without_the_crl_option_nothing_about_lists_happens(tmp_path):
    reloads = []
    acl_sync.run_sync(
        lambda: ["STG-000001"],
        env="staging",
        acl_path=tmp_path / "acl",
        state_path=tmp_path / "state.json",
        reload=lambda: reloads.append(1),
        owner=None,
        log=lambda _m: None,
    )
    assert not (tmp_path / "crl.pem").exists()
    assert "crl_numbers" not in json.loads((tmp_path / "state.json").read_text())


def test_a_dry_run_reports_the_lists_and_writes_nothing(rig, g1):
    rig.stored = [g1.sign([1])]
    job = acl_sync.CrlJob(rig.fetch_crls, rig.trust, rig.crl_path)
    acl_sync.run_sync(
        lambda: [],
        env="staging",
        acl_path=rig.acl,
        state_path=rig.state,
        reload=None,
        owner=None,
        dry_run=True,
        log=rig.logs.append,
        now=NOW,
        crl=job,
    )
    assert not rig.crl_path.exists()
    assert any("revocation lists OK" in line for line in rig.logs)


# ── the command line ─────────────────────────────────────────────────────────
def test_crl_and_trust_must_be_given_together(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ACL_SYNC_DATABASE_URL", "postgresql://reader@localhost/db")
    with pytest.raises(SystemExit):
        acl_sync.main(
            ["--env", "staging", "--acl", str(tmp_path / "a"), "--state", str(tmp_path / "s.json"),
             "--no-reload", "--crl", str(tmp_path / "crl.pem")]
        )  # fmt: skip
    assert "go together" in capsys.readouterr().err


def test_the_command_end_to_end(tmp_path, monkeypatch, g1):
    rig = Rig(tmp_path, g1)
    monkeypatch.setenv("ACL_SYNC_DATABASE_URL", "postgresql://reader@localhost/db")
    monkeypatch.setattr(acl_sync, "fetch_from_database", lambda url: ["STG-000001"])
    monkeypatch.setattr(acl_sync, "fetch_crls_from_database", lambda url: [g1.sign([5])])
    monkeypatch.setattr(acl_sync, "reload_broker", lambda unit: None)
    args = [
        "--env", "staging", "--acl", str(rig.acl), "--state", str(rig.state), "--unit", "x",
        "--owner", "", "--crl", str(rig.crl_path), "--trust", str(rig.trust),
    ]  # fmt: skip
    assert acl_sync.main(args) == 0
    assert rig.crl_path.exists()
    monkeypatch.setattr(acl_sync, "fetch_crls_from_database", lambda url: [])
    assert acl_sync.main(args) == 1  # a list problem is a failed run (visible in systemd)


def test_the_database_question_for_lists_is_read_only_and_newest_per_issuer():
    sql = acl_sync.CRL_SQL.upper()
    assert sql.lstrip().startswith("SELECT DISTINCT ON (ISSUER_FINGERPRINT)")
    assert "CRL_NUMBER DESC" in sql
    for word in ("INSERT", "UPDATE", "DELETE", "DROP"):
        assert word not in sql
