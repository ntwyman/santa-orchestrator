"""Disposable test PKI built with the system OpenSSL CLI. TEST FIXTURES ONLY.

Every key and certificate made here lives in a caller-supplied temporary
directory and must never be used for a real deployment. Arguments passed to
OpenSSL are fixed by this module; nothing comes from repository data.
"""
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import shutil
import subprocess

DOMAIN = "santa.test"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_STAMP = re.compile(r"\d{14}Z")


class PKIError(RuntimeError):
    pass


def available():
    return shutil.which("openssl") is not None


def _run(*args, cwd):
    proc = subprocess.run(["openssl", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=30)
    if proc.returncode:
        raise PKIError(f"openssl {args[0]} failed")
    return proc.stdout


def spiffe(role, name):
    if role not in ("operator", "controller", "worker") or not _NAME.fullmatch(name):
        raise PKIError("invalid identity")
    return f"spiffe://{DOMAIN}/{role}/{name}"


@dataclass(frozen=True)
class Leaf:
    cert: Path
    key: Path
    serial: str


class TestCA:
    """One private CA with an `openssl ca` database so it can revoke and publish CRLs."""

    def __init__(self, directory, name="test-root"):
        if not _NAME.fullmatch(name):
            raise PKIError("invalid CA name")
        self.dir = Path(directory) / name
        self.dir.mkdir(mode=0o700)
        (self.dir / "index.txt").write_text("")
        (self.dir / "crlnumber").write_text("1000\n")
        (self.dir / "openssl.cnf").write_text(
            "[ca]\ndefault_ca=ca_default\n[ca_default]\n"
            f"dir={self.dir}\ndatabase=$dir/index.txt\ncrlnumber=$dir/crlnumber\n"
            "default_md=sha256\ndefault_crl_days=1\n")
        self.cert, self.key = self.dir / "ca.pem", self.dir / "ca.key"
        _run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-keyout", str(self.key), "-out", str(self.cert), "-subj", f"/CN={name}", "-days", "2",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=self.dir)
        self._count = 0

    def issue(self, label, *, uris=(), dns=(), eku="clientAuth", not_before=None, not_after=None):
        """Issue a leaf. Key generated here for tests; real hosts generate their own (CSR flow)."""
        if not _NAME.fullmatch(label):
            raise PKIError("invalid label")
        for stamp in (not_before, not_after):
            if stamp is not None and not _STAMP.fullmatch(stamp):
                raise PKIError("invalid timestamp")
        self._count += 1
        stem = self.dir / f"{self._count:02d}-{label}"
        key, csr, cert, ext = (stem.with_suffix(s) for s in (".key", ".csr", ".pem", ".ext"))
        sans = [f"URI:{u}" for u in uris] + [f"DNS:{d}" for d in dns]
        lines = ["basicConstraints=critical,CA:FALSE", "keyUsage=critical,digitalSignature"]
        if sans:
            lines.append("subjectAltName=" + ",".join(sans))
        if eku:
            lines.append(f"extendedKeyUsage={eku}")
        ext.write_text("\n".join(lines) + "\n")
        _run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={label}", cwd=self.dir)
        serial = secrets.token_hex(8).upper().lstrip("0") or "1"
        validity = (["-not_before", not_before, "-not_after", not_after] if not_before or not_after
                    else ["-days", "1"])
        _run("x509", "-req", "-in", str(csr), "-CA", str(self.cert), "-CAkey", str(self.key),
             "-set_serial", "0x" + serial, *validity, "-extfile", str(ext), "-out", str(cert),
             cwd=self.dir)
        return Leaf(cert, key, serial)

    def revoke(self, leaf):
        _run("ca", "-config", str(self.dir / "openssl.cnf"), "-revoke", str(leaf.cert),
             "-keyfile", str(self.key), "-cert", str(self.cert), cwd=self.dir)

    def crl(self, path, *, last_update=None, next_update=None):
        """Write a PEM CRL. Dates (YYYYMMDDHHMMSSZ) allow a deliberately stale CRL."""
        args = ["ca", "-config", str(self.dir / "openssl.cnf"), "-gencrl", "-keyfile", str(self.key),
                "-cert", str(self.cert), "-out", str(path)]
        for flag, stamp in (("-crl_lastupdate", last_update), ("-crl_nextupdate", next_update)):
            if stamp is not None:
                if not _STAMP.fullmatch(stamp):
                    raise PKIError("invalid timestamp")
                args += [flag, stamp]
        _run(*args, cwd=self.dir)
        return Path(path)
