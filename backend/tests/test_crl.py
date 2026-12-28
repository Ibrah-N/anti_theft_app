"""Step 1.6b: tools/pki/crl.py, the revocation list library. It is the one place the rules for a
trustworthy list live, and the signer, the server and the broker's installer all use it."""

import datetime as dt
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS / "pki"))
import crl  # noqa: E402
import pki  # noqa: E402

DAY = dt.timedelta(days=1)


def _tree(env: str = "staging", purpose=pki.Purpose.OPERATING):
    root_key = pki.new_private_key()
    root = pki.create_root(env, root_key, purpose)
    key = pki.new_private_key()
    cert = pki.create_issuing(env, purpose, key, root, root_key)
    return root, cert, key


@pytest.fixture(scope="module")
def operating():
    return _tree()


@pytest.fixture(scope="module")
def enrollment():
    return _tree(purpose=pki.Purpose.ENROLLMENT)


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def entries(*serials: int) -> list[crl.RevokedEntry]:
    return [crl.RevokedEntry(s, now() - dt.timedelta(minutes=1)) for s in serials]


def make(operating, *serials, **kwargs) -> bytes:
    root, ca, key = operating
    return crl.build_crl(ca, key, entries(*serials), now=kwargs.pop("at", now()), **kwargs)


def raw_builder(operating, *, last=None, next_=..., number=5, extra=(), at=None):
    """A CRL built by hand so a test can break one rule at a time."""
    root, ca, key = operating
    at = at or now()
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca.subject)
        .last_update(last or at - dt.timedelta(minutes=5))
    )
    if next_ is ...:
        next_ = at + 30 * DAY
    builder = builder.next_update(next_)
    if number is not None:
        builder = builder.add_extension(x509.CRLNumber(number), critical=False)
    for extension, critical in extra:
        builder = builder.add_extension(extension, critical=critical)
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


# ── making and checking ──────────────────────────────────────────────────────
def test_a_list_we_sign_passes_our_own_checks(operating):
    root, ca, key = operating
    at = now()
    pem = crl.build_crl(ca, key, entries(0xABC, 0x123), now=at)
    info = crl.verify_crl(pem, [ca], now=at)
    assert info.revoked == {0xABC, 0x123}
    assert info.number == int(at.timestamp())
    assert info.issuer_fingerprint == crl.fingerprint(ca)
    assert info.next_update - info.this_update == dt.timedelta(
        days=crl.DEFAULT_VALIDITY_DAYS, minutes=5
    )


def test_an_empty_list_is_valid(operating):
    root, ca, key = operating
    info = crl.verify_crl(make(operating), [ca], now=now())
    assert info.revoked == frozenset()


def test_the_list_starts_a_little_in_the_past_so_a_slow_clock_cannot_reject_it(operating):
    root, ca, key = operating
    info = crl.verify_crl(make(operating, 1), [ca], now=now())
    assert info.this_update <= now() - dt.timedelta(minutes=4)


def test_duplicates_are_listed_once_and_the_output_is_stable(operating):
    root, ca, key = operating
    at = now()
    one = crl.build_crl(ca, key, entries(5, 3, 5, 3, 9), now=at, number=7)
    info = crl.verify_crl(one, [ca], now=at)
    assert info.revoked == {3, 5, 9}
    assert len(x509.load_pem_x509_crl(one)) == 3


def test_a_big_list_works(operating):
    root, ca, key = operating
    big = make(operating, *range(1, 3001))
    assert len(crl.verify_crl(big, [ca], now=now()).revoked) == 3000


def test_the_number_can_be_chosen_and_must_grow(operating):
    root, ca, key = operating
    at = now()
    first = crl.build_crl(ca, key, [], now=at, number=10)
    assert crl.verify_crl(first, [ca], now=at, previous_number=9).number == 10
    for previous in (10, 11, 5000):
        with pytest.raises(crl.CrlError, match="not newer"):
            crl.verify_crl(first, [ca], now=at, previous_number=previous)


@pytest.mark.parametrize("days", [0, -1, crl.MAX_VALIDITY_DAYS + 1])
def test_we_refuse_to_sign_a_silly_validity(operating, days):
    with pytest.raises(crl.CrlError, match="validity"):
        make(operating, validity_days=days)


@pytest.mark.parametrize("number", [0, -3, crl.MAX_NUMBER + 1])
def test_we_refuse_to_sign_a_silly_number(operating, number):
    with pytest.raises(crl.CrlError, match="number"):
        make(operating, number=number)


# ── everything the server must turn away ─────────────────────────────────────
def test_a_list_from_a_ca_we_do_not_trust_is_refused(operating, enrollment):
    other = make(enrollment)  # a perfectly good list, from the OTHER tree's CA
    with pytest.raises(crl.CrlError, match="not issued by one of our"):
        crl.verify_crl(other, [operating[1]], now=now())


def test_a_forged_signature_is_refused(operating):
    root, ca, key = operating
    other_key = pki.new_private_key()  # same name as our CA, different key
    forged = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca.subject)
        .last_update(now() - dt.timedelta(minutes=5))
        .next_update(now() + 30 * DAY)
        .add_extension(x509.CRLNumber(99), critical=False)
        .sign(other_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    with pytest.raises(crl.CrlError, match="signature"):
        crl.verify_crl(forged, [ca], now=now())


def test_a_list_changed_after_signing_is_refused(operating):
    root, ca, key = operating
    original = x509.load_pem_x509_crl(make(operating, 100))
    der = bytearray(original.public_bytes(serialization.Encoding.DER))
    position = der.find(bytes([100]))  # the one revoked serial number
    assert position > 0
    der[position] = 101  # quietly change which certificate is listed
    changed = x509.load_der_x509_crl(bytes(der)).public_bytes(serialization.Encoding.PEM)
    with pytest.raises(crl.CrlError, match="signature"):
        crl.verify_crl(changed, [ca], now=now())


def test_a_list_dated_in_the_future_is_refused(operating):
    root, ca, key = operating
    future = make(operating, at=now() + 2 * DAY)
    with pytest.raises(crl.CrlError, match="future"):
        crl.verify_crl(future, [ca], now=now())


def test_an_expired_list_is_refused_because_the_broker_would_lock_everyone_out(operating):
    root, ca, key = operating
    old = make(operating, at=now() - 90 * DAY, validity_days=60)
    with pytest.raises(crl.CrlError, match="expired"):
        crl.verify_crl(old, [ca], now=now())


def test_a_list_valid_for_years_is_refused_as_a_probable_typo(operating):
    root, ca, key = operating
    long = raw_builder(operating, next_=now() + 3650 * DAY)
    with pytest.raises(crl.CrlError, match="more than"):
        crl.verify_crl(long, [ca], now=now())


def test_a_list_with_no_number_is_refused(operating):
    root, ca, key = operating
    with pytest.raises(crl.CrlError, match="no CRL number"):
        crl.verify_crl(raw_builder(operating, number=None), [ca], now=now())


def test_delta_and_scoped_lists_are_refused(operating):
    root, ca, key = operating
    delta = raw_builder(operating, extra=[(x509.DeltaCRLIndicator(3), True)])
    scoped = raw_builder(
        operating,
        extra=[
            (
                x509.IssuingDistributionPoint(
                    full_name=None,
                    relative_name=None,
                    only_contains_user_certs=True,
                    only_contains_ca_certs=False,
                    only_some_reasons=None,
                    indirect_crl=False,
                    only_contains_attribute_certs=False,
                ),
                True,
            )
        ],
    )
    for pem in (delta, scoped):
        with pytest.raises(crl.CrlError, match="plain full CRL"):
            crl.verify_crl(pem, [ca], now=now())


def test_a_list_signed_by_an_expired_ca_is_refused(operating):
    root, ca, key = operating
    with pytest.raises(crl.CrlError, match="not valid right now"):
        crl.verify_crl(make(operating), [ca], now=ca.not_valid_after_utc + DAY)


@pytest.mark.parametrize(
    "blob",
    [b"", b"hello", b"-----BEGIN X509 CRL-----\nnot base64\n-----END X509 CRL-----\n"],
)
def test_junk_is_refused(operating, blob):
    with pytest.raises(crl.CrlError):
        crl.verify_crl(blob, [operating[1]], now=now())


def test_two_lists_in_one_file_are_refused(operating):
    pem = make(operating, 1)
    with pytest.raises(crl.CrlError, match="exactly one"):
        crl.verify_crl(pem + pem, [operating[1]], now=now())


def test_an_oversized_upload_is_refused(operating):
    with pytest.raises(crl.CrlError, match="too large"):
        crl.verify_crl(b"x" * (crl.MAX_CRL_BYTES + 1), [operating[1]], now=now())


def test_with_two_generations_of_one_ca_the_right_one_signs_it(operating):
    root, ca, key = operating
    key2 = pki.new_private_key()
    root_key = pki.new_private_key()
    root2 = pki.create_root("staging", root_key, pki.Purpose.OPERATING)
    ca2 = pki.create_issuing("staging", pki.Purpose.OPERATING, key2, root2, root_key, generation=2)
    pem2 = crl.build_crl(ca2, key2, entries(7), now=now())
    info = crl.verify_crl(pem2, [ca, ca2], now=now())
    assert info.issuer_fingerprint == crl.fingerprint(ca2) and info.revoked == {7}
    info1 = crl.verify_crl(make(operating, 8), [ca, ca2], now=now())
    assert info1.issuer_fingerprint == crl.fingerprint(ca)


# ── reading a trust bundle ───────────────────────────────────────────────────
def test_only_the_issuing_cas_are_picked_out_of_a_bundle(operating):
    root, ca, key = operating
    bundle = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in (root, ca))
    found = crl.issuing_cas(crl.read_certificates(bundle))
    assert [crl.fingerprint(c) for c in found] == [crl.fingerprint(ca)]  # the root is left out


def test_a_file_that_is_not_certificates_is_refused():
    with pytest.raises(crl.CrlError):
        crl.read_certificates(b"nothing here")


# ── the real judge: OpenSSL, which is what the broker uses ───────────────────
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
def test_openssl_agrees_that_our_list_is_good_and_shows_what_is_on_it(operating, tmp_path):
    root, ca, key = operating
    (tmp_path / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "list.pem").write_bytes(make(operating, 0xABC))
    shown = subprocess.run(
        ["openssl", "crl", "-in", str(tmp_path / "list.pem"), "-CAfile", str(tmp_path / "ca.pem"),
         "-verify", "-noout", "-crlnumber", "-nextupdate"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert shown.returncode == 0 and "verify OK" in shown.stderr + shown.stdout
    assert "crlNumber=" in shown.stdout and "nextUpdate=" in shown.stdout
    text = subprocess.run(
        ["openssl", "crl", "-in", str(tmp_path / "list.pem"), "-noout", "-text"],
        capture_output=True, text=True,
    ).stdout  # fmt: skip
    assert "Serial Number: 0ABC" in text.upper().replace("SERIAL NUMBER: ", "Serial Number: ")
