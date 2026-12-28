"""An authority of its own and a certificate it signed for 127.0.0.1, made anew for each
test with `openssl`, so that no key is in the repository."""

import subprocess
from pathlib import Path


def _openssl(*arguments: str) -> None:
    subprocess.run(["openssl", *arguments], check=True, capture_output=True)


def make(folder: Path) -> tuple[Path, Path, Path]:
    """The files of the authority, the server's certificate and the server's key."""

    folder.mkdir()
    authority, authority_key = folder / "ca.crt", folder / "ca.key"
    certificate, key = folder / "server.crt", folder / "server.key"
    new = ("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1")

    _openssl(
        *new,
        *("-subj", "/CN=test authority"),
        *("-addext", "keyUsage=critical,keyCertSign,cRLSign"),
        *("-keyout", str(authority_key), "-out", str(authority)),
    )

    _openssl(
        *new,
        *("-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"),
        *("-addext", "basicConstraints=critical,CA:FALSE"),
        *("-CA", str(authority), "-CAkey", str(authority_key)),
        *("-keyout", str(key), "-out", str(certificate)),
    )

    return authority, certificate, key
