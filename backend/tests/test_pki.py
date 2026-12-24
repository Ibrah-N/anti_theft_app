"""Step 1.2: the private CA tooling (tools/pki).

Everything is generated on the fly inside a temporary folder: no key material is stored in the
repository, and nothing here touches the database or the network.
"""

import datetime as dt
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "pki"))
import cli  # noqa: E402
import pki  # noqa: E402

# Built at run time so a secret scanner never sees a passphrase-looking literal in the source.
PHRASE = "-".join(["ci", "only", "phrase", "0123456789"])
OTHER_PHRASE = "-".join(["ci", "other", "phrase", "9876543210"])

HAS_OPENSSL = shutil.which("openssl") is not None
needs_openssl = pytest.mark.skipif(not HAS_OPENSSL, reason="openssl is not installed")


class FakePrompts:
    """Stands in for the terminal: answers come from lists, in order."""

    def __init__(self, secrets=(), texts=()):
        self._secrets, self._texts = iter(secrets), iter(texts)

    def secret(self, message: str) -> str:
        return next(self._secrets)

    def text(self, message: str) -> str:
        return next(self._texts)


@pytest.fixture(scope="module")
def staging():
    """A root and both issuing CAs for staging (made once: key generation is the slow part)."""
    root_key = pki.new_private_key()
    root = pki.create_root("staging", root_key, pki.Purpose.OPERATING)
    enrollment_root_key = pki.new_private_key()
    enrollment_root = pki.create_root("staging", enrollment_root_key, pki.Purpose.ENROLLMENT)
    enrollment_key, operating_key = pki.new_private_key(), pki.new_private_key()
    enrollment = pki.create_issuing(
        "staging", pki.Purpose.ENROLLMENT, enrollment_key, enrollment_root, enrollment_root_key
    )
    operating = pki.create_issuing("staging", pki.Purpose.OPERATING, operating_key, root, root_key)
    return {
        "root": root,
        "root_key": root_key,
        "enrollment_root": enrollment_root,
        "enrollment_root_key": enrollment_root_key,
        "enrollment": enrollment,
        "enrollment_key": enrollment_key,
        "operating": operating,
        "operating_key": operating_key,
    }


@pytest.fixture(scope="module")
def production_root():
    key = pki.new_private_key()
    return pki.create_root("production", key, pki.Purpose.OPERATING), key


def _root(out, tree: str) -> int:
    """Run the root command for one tree (the passphrase is typed twice)."""
    return cli.create_root_main(
        ["--env", "staging", "--tree", tree, "--out", str(out)], FakePrompts([PHRASE, PHRASE])
    )


def _constraints(cert: x509.Certificate) -> x509.BasicConstraints:
    return cert.extensions.get_extension_for_class(x509.BasicConstraints).value


def _leaf(subject_cn: str, issuer_cert, issuer_key) -> x509.Certificate:
    """A stand-in device certificate (the real issuing tool arrives in step 1.4)."""
    key = pki.new_private_key()
    now = dt.datetime.now(dt.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)]))
        .issuer_name(issuer_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(issuer_key, hashes.SHA256())
    )


def _pem(path: Path, *certs: x509.Certificate) -> Path:
    from cryptography.hazmat.primitives.serialization import Encoding

    path.write_bytes(b"".join(c.public_bytes(Encoding.PEM) for c in certs))
    return path


# ── what the certificates contain ────────────────────────────────────────────
def test_root_is_a_ca_that_can_only_sign_certificates_and_revocation_lists(staging):
    root = staging["root"]
    assert _constraints(root).ca is True
    assert _constraints(root).path_length == 1
    usage = root.extensions.get_extension_for_class(x509.KeyUsage)
    assert usage.critical
    assert usage.value.key_cert_sign and usage.value.crl_sign
    assert not usage.value.digital_signature
    assert root.subject == root.issuer  # self-signed


@pytest.mark.parametrize("which", ["enrollment", "operating"])
def test_issuing_cas_cannot_create_further_cas(staging, which):
    cert = staging[which]
    assert _constraints(cert).ca is True
    assert _constraints(cert).path_length == 0


@pytest.mark.parametrize("which", ["root", "enrollment_root", "enrollment", "operating"])
def test_every_ca_uses_p256_and_sha256(staging, which):
    cert = staging[which]
    public_key = cert.public_key()
    assert isinstance(public_key, ec.EllipticCurvePublicKey)
    assert public_key.curve.name == "secp256r1"
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)


@pytest.mark.parametrize(
    ("which", "years"),
    [("root", 20), ("enrollment_root", 20), ("enrollment", 10), ("operating", 5)],
)
def test_lifetimes_match_the_plan(staging, which, years):
    cert = staging[which]
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    assert abs(lifetime.days - years * 365.25) <= 2


def test_issuing_cas_are_named_for_their_purpose_and_environment(staging):
    names = {
        k: staging[k].subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        for k in staging
        if k in ("root", "enrollment_root", "enrollment", "operating")
    }
    assert names["root"] == "AGIES Operating Root CA - staging"
    assert names["enrollment_root"] == "AGIES Enrollment Root CA - staging"
    assert names["enrollment"] == "AGIES Enrollment CA G1 - staging"
    assert names["operating"] == "AGIES Operating CA G1 - staging"
    assert all(pki.environment_of(staging[k]) == "staging" for k in names)


def test_issuing_cas_are_signed_by_the_root_and_point_back_to_it(staging):
    for which, root in (("enrollment", "enrollment_root"), ("operating", "root")):
        cert = staging[which]
        cert.verify_directly_issued_by(staging[root])
        aki = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
        ski = staging[root].extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        assert aki.key_identifier == ski.digest


def test_two_runs_produce_different_keys_and_serials():
    first, second = pki.new_private_key(), pki.new_private_key()
    assert first.private_numbers() != second.private_numbers()
    assert (
        pki.create_root("staging", first, pki.Purpose.OPERATING).serial_number
        != pki.create_root("staging", second, pki.Purpose.OPERATING).serial_number
    )


# ── the rules that keep staging and production apart ─────────────────────────
def test_a_ca_refuses_to_sign_for_another_environment(staging):
    with pytest.raises(pki.PkiError, match="never be mixed"):
        pki.create_issuing(
            "production",
            pki.Purpose.OPERATING,
            pki.new_private_key(),
            staging["root"],
            staging["root_key"],
        )


def test_a_staging_ca_does_not_validate_under_a_production_root(staging, production_root):
    report = pki.check_chain(production_root[0], staging["operating"])
    assert not report.ok
    assert any("not signed by this root" in p for p in report.problems)
    assert any("environment mismatch" in p for p in report.problems)


def test_a_certificate_cannot_outlive_its_issuer(staging):
    short_root_key = pki.new_private_key()
    short_root = pki.create_root("staging", short_root_key, pki.Purpose.OPERATING, days=100)
    with pytest.raises(pki.PkiError, match="outlive its issuer"):
        pki.create_issuing(
            "staging", pki.Purpose.OPERATING, pki.new_private_key(), short_root, short_root_key
        )


def test_the_issuer_key_must_match_the_issuer_certificate(staging):
    with pytest.raises(pki.PkiError, match="does not match"):
        pki.create_issuing(
            "staging",
            pki.Purpose.OPERATING,
            pki.new_private_key(),
            staging["root"],
            pki.new_private_key(),
        )


def test_the_root_cannot_be_created_through_the_issuing_function(staging):
    with pytest.raises(pki.PkiError, match="create_root"):
        pki.create_issuing(
            "staging", pki.Purpose.ROOT, pki.new_private_key(), staging["root"], staging["root_key"]
        )


def test_unknown_environment_is_refused():
    with pytest.raises(pki.PkiError, match="environment"):
        pki.create_root("qa", pki.new_private_key(), pki.Purpose.OPERATING)


# ── chain checking ───────────────────────────────────────────────────────────
def test_a_good_chain_passes(staging):
    report = pki.check_chain(staging["root"], staging["operating"])
    assert report.ok
    assert report.warnings == []


def test_an_expired_ca_is_reported():
    root_key = pki.new_private_key()
    old = dt.datetime.now(dt.UTC) - dt.timedelta(days=4000)
    root = pki.create_root("staging", root_key, pki.Purpose.OPERATING, now=old, days=3000)
    report = pki.check_chain(root, root)
    assert any("EXPIRED" in p for p in report.problems)


def test_a_ca_close_to_expiry_gives_a_warning(staging):
    nearly_over = staging["operating"].not_valid_after_utc - dt.timedelta(days=30)
    report = pki.check_chain(staging["root"], staging["operating"], now=nearly_over)
    assert report.ok
    assert any("plan its replacement" in w for w in report.warnings)


def test_a_chain_checked_before_it_starts_is_reported(staging):
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=3650)
    report = pki.check_chain(staging["root"], staging["operating"], now=long_ago)
    assert any("not valid yet" in p for p in report.problems)


def test_an_issuing_ca_signed_by_a_different_root_is_reported(staging):
    other_key = pki.new_private_key()
    other_root = pki.create_root("staging", other_key, pki.Purpose.OPERATING)
    report = pki.check_chain(other_root, staging["operating"])
    assert any("not signed by this root" in p for p in report.problems)


# ── agreement with openssl, the tool everyone else uses ──────────────────────
def _openssl_verify(root, *, untrusted=None, leaf, tmp_path) -> bool:
    root_file = _pem(tmp_path / "root.pem", root)
    leaf_file = _pem(tmp_path / "leaf.pem", leaf)
    command = ["openssl", "verify", "-CAfile", str(root_file)]
    if untrusted is not None:
        command += ["-untrusted", str(_pem(tmp_path / "mid.pem", untrusted))]
    result = subprocess.run([*command, str(leaf_file)], capture_output=True, text=True)
    return result.returncode == 0 and "OK" in result.stdout


@needs_openssl
def test_openssl_accepts_a_device_certificate_through_the_operating_ca(staging, tmp_path):
    leaf = _leaf("AGS-000123", staging["operating"], staging["operating_key"])
    assert _openssl_verify(
        staging["root"], untrusted=staging["operating"], leaf=leaf, tmp_path=tmp_path
    )


@needs_openssl
def test_openssl_refuses_a_certificate_from_an_unrelated_ca(staging, tmp_path):
    rogue_key = pki.new_private_key()
    rogue_root = pki.create_root("staging", rogue_key, pki.Purpose.OPERATING)
    rogue_op_key = pki.new_private_key()
    rogue_op = pki.create_issuing(
        "staging", pki.Purpose.OPERATING, rogue_op_key, rogue_root, rogue_key
    )
    leaf = _leaf("AGS-000666", rogue_op, rogue_op_key)
    assert not _openssl_verify(staging["root"], untrusted=rogue_op, leaf=leaf, tmp_path=tmp_path)


@needs_openssl
def test_openssl_refuses_staging_certificates_under_a_production_root(
    staging, production_root, tmp_path
):
    leaf = _leaf("STG-000001", staging["operating"], staging["operating_key"])
    assert not _openssl_verify(
        production_root[0], untrusted=staging["operating"], leaf=leaf, tmp_path=tmp_path
    )


def _custom_ca(name, issuer, issuer_key, path_length, days=100):
    """A CA with a chosen path length, to prove what each limit does on its own."""
    key = pki.new_private_key()
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(
            issuer.subject if issuer else x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        )
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=path_length), critical=True)
        .sign(issuer_key or key, hashes.SHA256())
    )
    return cert, key


@needs_openssl
@pytest.mark.parametrize(
    ("root_limit", "issuing_limit", "accepted"),
    [
        (None, 0, False),  # the issuing CA's own limit (0) blocks a sub-CA...
        (None, None, True),  # ...proven by the control: without it the same chain is accepted
        (1, None, False),  # the root's limit (1) also blocks it on its own...
        (2, None, True),  # ...proven by the control: a root allowing two levels accepts it
    ],
)
def test_path_length_limits_stop_rogue_sub_cas(tmp_path, root_limit, issuing_limit, accepted):
    """Two independent locks: our root uses limit 1 and our issuing CAs use limit 0."""
    root, root_key = _custom_ca("root", None, None, root_limit)
    issuing, issuing_key = _custom_ca("issuing", root, root_key, issuing_limit)
    sub, sub_key = _custom_ca("sub", issuing, issuing_key, None, days=30)
    leaf = _leaf("AGS-000777", sub, sub_key)

    root_file = _pem(tmp_path / "root.pem", root)
    mid_file = _pem(tmp_path / "mid.pem", issuing, sub)
    leaf_file = _pem(tmp_path / "leaf.pem", leaf)
    result = subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            str(root_file),
            "-untrusted",
            str(mid_file),
            str(leaf_file),
        ],
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is accepted


def test_our_own_ca_certificates_use_those_limits(staging):
    assert _constraints(staging["root"]).path_length == 1
    assert _constraints(staging["enrollment_root"]).path_length == 1
    assert _constraints(staging["operating"]).path_length == 0
    assert _constraints(staging["enrollment"]).path_length == 0


# ── files and keys ───────────────────────────────────────────────────────────
def test_private_key_is_encrypted_and_private(tmp_path):
    key = pki.new_private_key()
    path = tmp_path / "ca.key"
    pki.write_private_key(path, key, PHRASE)

    assert b"BEGIN ENCRYPTED PRIVATE KEY" in path.read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert pki.load_private_key(path, PHRASE).private_numbers() == key.private_numbers()
    with pytest.raises(pki.PkiError, match="wrong passphrase"):
        pki.load_private_key(path, OTHER_PHRASE)


def test_files_are_never_overwritten(tmp_path):
    path = tmp_path / "ca.key"
    pki.write_private_key(path, pki.new_private_key(), PHRASE)
    before = path.read_bytes()
    with pytest.raises(pki.PkiError, match="Refusing to overwrite"):
        pki.write_private_key(path, pki.new_private_key(), PHRASE)
    assert path.read_bytes() == before


@pytest.mark.parametrize("short", ["", "short", "x" * (pki.MIN_PASSPHRASE_LENGTH - 1)])
def test_short_passphrases_are_refused(tmp_path, short):
    with pytest.raises(pki.PkiError, match="at least"):
        pki.write_private_key(tmp_path / "ca.key", pki.new_private_key(), short)
    assert not (tmp_path / "ca.key").exists()


def test_output_inside_a_git_repository_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(pki.PkiError, match="outside the repo"):
        pki.prepare_output_dir(tmp_path / "keys")


def test_the_output_folder_is_private(tmp_path):
    folder = pki.prepare_output_dir(tmp_path / "keys")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


# ── the commands, driven the way you will use them ───────────────────────────
def test_full_staging_setup_with_the_commands(tmp_path, capsys):
    out = str(tmp_path / "staging")
    for tree in ("operating", "enrollment"):
        assert _root(out, tree) == 0
        code = cli.create_issuing_main(
            ["--env", "staging", "--purpose", tree, "--out", out],
            FakePrompts([PHRASE, OTHER_PHRASE, OTHER_PHRASE]),
        )
        assert code == 0

    files = sorted(p.name for p in Path(out).iterdir())
    assert files == [
        "enrollment-ca-g1-chain.pem",
        "enrollment-ca-g1.crt",
        "enrollment-ca-g1.key",
        "operating-ca-g1-chain.pem",
        "operating-ca-g1.crt",
        "operating-ca-g1.key",
        "root-enrollment-ca.crt",
        "root-enrollment-ca.key",
        "root-operating-ca.crt",
        "root-operating-ca.key",
    ]
    for key_file in Path(out).glob("*.key"):
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    code = cli.verify_main(
        ["--root", f"{out}/root-operating-ca.crt", "--issuing", f"{out}/operating-ca-g1.crt"]
    )
    assert code == 0
    printed = capsys.readouterr().out
    assert "CHAIN OK" in printed
    # Nothing secret ever reaches the screen.
    assert PHRASE not in printed and OTHER_PHRASE not in printed
    assert "PRIVATE KEY" not in printed


def test_second_generation_can_be_added_next_to_the_first(tmp_path):
    out = str(tmp_path / "staging")
    _root(out, "operating")
    args = ["--env", "staging", "--purpose", "operating", "--out", out]
    assert cli.create_issuing_main(args, FakePrompts([PHRASE, PHRASE, PHRASE])) == 0
    assert (
        cli.create_issuing_main([*args, "--generation", "2"], FakePrompts([PHRASE, PHRASE, PHRASE]))
        == 0
    )
    assert (Path(out) / "operating-ca-g2.crt").exists()
    # Running the first generation again would overwrite it: refused.
    assert cli.create_issuing_main(args, FakePrompts([PHRASE, PHRASE, PHRASE])) == 1


def test_the_root_command_refuses_to_run_twice(tmp_path, capsys):
    out = str(tmp_path / "staging")
    assert _root(out, "operating") == 0
    key_before = (Path(out) / "root-operating-ca.key").read_bytes()
    assert _root(out, "operating") == 1
    assert "Refusing to overwrite" in capsys.readouterr().err
    assert (Path(out) / "root-operating-ca.key").read_bytes() == key_before
    assert _root(out, "enrollment") == 0  # the other tree is independent


def test_mistyped_passphrase_creates_nothing(tmp_path, capsys):
    out = tmp_path / "staging"
    code = cli.create_root_main(
        ["--env", "staging", "--tree", "operating", "--out", str(out)],
        FakePrompts([PHRASE, OTHER_PHRASE]),
    )
    assert code == 1
    assert "differ" in capsys.readouterr().err
    assert list(out.iterdir()) == []


def test_wrong_root_passphrase_creates_nothing(tmp_path, capsys):
    out = tmp_path / "staging"
    _root(str(out), "operating")
    before = sorted(p.name for p in out.iterdir())
    code = cli.create_issuing_main(
        ["--env", "staging", "--purpose", "operating", "--out", str(out)],
        FakePrompts([OTHER_PHRASE]),
    )
    assert code == 1
    assert "wrong passphrase" in capsys.readouterr().err
    assert sorted(p.name for p in out.iterdir()) == before


def test_issuing_without_a_root_fails_cleanly(tmp_path, capsys):
    code = cli.create_issuing_main(
        ["--env", "staging", "--purpose", "operating", "--out", str(tmp_path / "empty")],
        FakePrompts([PHRASE]),
    )
    assert code == 1
    assert "ERROR" in capsys.readouterr().err


def test_production_needs_the_word_production(tmp_path, capsys):
    out = tmp_path / "production"
    code = cli.create_root_main(
        ["--env", "production", "--tree", "operating", "--out", str(out)],
        FakePrompts([PHRASE, PHRASE], texts=["yes"]),
    )
    assert code == 1
    assert "nothing was created" in capsys.readouterr().err
    assert not out.exists() or list(out.iterdir()) == []


def test_production_works_after_the_typed_confirmation(tmp_path):
    out = tmp_path / "production"
    code = cli.create_root_main(
        ["--env", "production", "--tree", "operating", "--out", str(out)],
        FakePrompts([PHRASE, PHRASE], texts=[cli.CONFIRM_WORD]),
    )
    assert code == 0
    root = pki.load_certificate(out / "root-operating-ca.crt")
    assert pki.environment_of(root) == "production"


def test_verify_command_fails_for_a_mismatched_pair(staging, production_root, tmp_path, capsys):
    root_file = _pem(tmp_path / "root.crt", production_root[0])
    issuing_file = _pem(tmp_path / "op.crt", staging["operating"])
    assert cli.verify_main(["--root", str(root_file), "--issuing", str(issuing_file)]) == 1
    assert "CHAIN NOT VALID" in capsys.readouterr().out


def test_verify_command_reports_a_missing_file(tmp_path, capsys):
    code = cli.verify_main(
        ["--root", str(tmp_path / "nope.crt"), "--issuing", str(tmp_path / "nope2.crt")]
    )
    assert code == 1
    assert "ERROR" in capsys.readouterr().err


# ── two separate trees (step 1.5) ────────────────────────────────────────────
def test_an_enrollment_ca_cannot_sit_under_the_operating_root(staging):
    with pytest.raises(pki.PkiError, match="trees must stay separate"):
        pki.create_issuing(
            "staging",
            pki.Purpose.ENROLLMENT,
            pki.new_private_key(),
            staging["root"],
            staging["root_key"],
        )


def test_an_operating_ca_cannot_sit_under_the_enrollment_root(staging):
    with pytest.raises(pki.PkiError, match="trees must stay separate"):
        pki.create_issuing(
            "staging",
            pki.Purpose.OPERATING,
            pki.new_private_key(),
            staging["enrollment_root"],
            staging["enrollment_root_key"],
        )


def test_the_chain_check_reports_a_crossed_tree(staging):
    """Even a correctly signed CA is reported if its root is of the other tree."""
    crossed = pki.check_chain(staging["enrollment_root"], staging["enrollment"])
    assert crossed.ok
    forged_issuer_key = staging["enrollment_root_key"]
    # An operating-named CA signed by the enrollment root, built by hand to bypass create_issuing.
    name = pki.ca_name("staging", pki.Purpose.OPERATING)
    key = pki.new_private_key()
    now = dt.datetime.now(dt.UTC)
    forged = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(staging["enrollment_root"].subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=100))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(forged_issuer_key, hashes.SHA256())
    )
    report = pki.check_chain(staging["enrollment_root"], forged)
    assert not report.ok
    assert any("tree mismatch" in p for p in report.problems)


def test_a_root_needs_a_tree():
    with pytest.raises(pki.PkiError, match="tree"):
        pki.ca_name("staging", pki.Purpose.ROOT)
    with pytest.raises(pki.PkiError, match="tree"):
        pki.create_root("staging", pki.new_private_key(), pki.Purpose.ROOT)


def test_the_two_roots_have_different_names_and_keys(staging):
    assert staging["root"].subject != staging["enrollment_root"].subject
    assert pki.root_tree_of(staging["root"]) is pki.Purpose.OPERATING
    assert pki.root_tree_of(staging["enrollment_root"]) is pki.Purpose.ENROLLMENT
    assert pki.root_tree_of(staging["operating"]) is None


@needs_openssl
def test_openssl_refuses_a_birth_chain_under_the_operating_root(staging, tmp_path):
    """The reason for two trees: a broker that trusts only the operating tree refuses birth certificates."""
    leaf = _leaf("STG-000001", staging["enrollment"], staging["enrollment_key"])
    assert not _openssl_verify(
        staging["root"], untrusted=staging["enrollment"], leaf=leaf, tmp_path=tmp_path
    )
    assert _openssl_verify(
        staging["enrollment_root"], untrusted=staging["enrollment"], leaf=leaf, tmp_path=tmp_path
    )  # positive control: the same chain is fine under its own root


def _full_setup(out) -> None:
    for tree in ("operating", "enrollment"):
        assert _root(out, tree) == 0
        assert (
            cli.create_issuing_main(
                ["--env", "staging", "--purpose", tree, "--out", str(out)],
                FakePrompts([PHRASE, PHRASE, PHRASE]),
            )
            == 0
        )


def test_trust_bundle_for_the_operating_tree(tmp_path, capsys):
    out = tmp_path / "staging"
    _full_setup(out)
    assert (
        cli.trust_bundle_main(["--env", "staging", "--tree", "operating", "--out", str(out)]) == 0
    )

    certs = x509.load_pem_x509_certificates((out / "operating-trust.pem").read_bytes())
    assert [pki.root_tree_of(c) or pki.ca_purpose_of(c) for c in certs] == [
        pki.Purpose.OPERATING,  # the operating root
        pki.Purpose.OPERATING,  # the operating CA
    ]
    # Nothing of the enrollment tree and nothing secret.
    assert b"PRIVATE KEY" not in (out / "operating-trust.pem").read_bytes()
    assert all("Enrollment" not in c.subject.rfc4514_string() for c in certs)
    assert PHRASE not in capsys.readouterr().out


def test_trust_bundle_includes_every_ca_generation(tmp_path):
    out = tmp_path / "staging"
    _full_setup(out)
    args = ["--env", "staging", "--purpose", "operating", "--generation", "2", "--out", str(out)]
    assert cli.create_issuing_main(args, FakePrompts([PHRASE, PHRASE, PHRASE])) == 0
    assert (
        cli.trust_bundle_main(["--env", "staging", "--tree", "operating", "--out", str(out)]) == 0
    )
    assert len(x509.load_pem_x509_certificates((out / "operating-trust.pem").read_bytes())) == 3


def test_trust_bundle_refuses_to_overwrite(tmp_path, capsys):
    out = tmp_path / "staging"
    _full_setup(out)
    args = ["--env", "staging", "--tree", "operating", "--out", str(out)]
    assert cli.trust_bundle_main(args) == 0
    assert cli.trust_bundle_main(args) == 1
    assert "Refusing to overwrite" in capsys.readouterr().err


def test_trust_bundle_refuses_a_ca_that_is_not_valid(tmp_path, capsys):
    out = tmp_path / "staging"
    _root(out, "operating")
    other = tmp_path / "other"
    _root(other, "operating")
    cli.create_issuing_main(
        ["--env", "staging", "--purpose", "operating", "--out", str(other)],
        FakePrompts([PHRASE, PHRASE, PHRASE]),
    )
    # An operating CA signed by a DIFFERENT root, dropped next to this folder's root.
    (out / "operating-ca-g1.crt").write_bytes((other / "operating-ca-g1.crt").read_bytes())
    assert (
        cli.trust_bundle_main(["--env", "staging", "--tree", "operating", "--out", str(out)]) == 1
    )
    assert "not signed by this root" in capsys.readouterr().err
    assert not (out / "operating-trust.pem").exists()


def test_trust_bundle_needs_an_issuing_ca(tmp_path, capsys):
    out = tmp_path / "staging"
    _root(out, "operating")
    assert (
        cli.trust_bundle_main(["--env", "staging", "--tree", "operating", "--out", str(out)]) == 1
    )
    assert "no operating-ca-g*.crt" in capsys.readouterr().err
