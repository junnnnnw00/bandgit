"""Secure credential resolution via environment variables and macOS Keychain.

NEVER reads or writes credentials inside any repository directory, `project.json`,
or source files.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass

KEYCHAIN_SERVICE = "bandgit.s3"


@dataclass(frozen=True)
class S3Credentials:
    access_key_id: str
    secret_access_key: str
    session_token: str = ""
    source: str = "env"


def _keychain_get(service: str, account: str) -> str | None:
    """Read a secret from macOS Keychain via `keyring` or native `security` CLI."""
    try:
        import keyring  # type: ignore

        val = keyring.get_password(service, account)
        if val:
            return val
    except Exception:
        pass

    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    service,
                    "-a",
                    account,
                    "-w",
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except Exception:
            pass
    return None


def _keychain_set(service: str, account: str, secret: str) -> None:
    """Store a secret in macOS Keychain (never on disk in plaintext)."""
    try:
        import keyring  # type: ignore

        keyring.set_password(service, account, secret)
        return
    except Exception:
        pass

    if sys.platform == "darwin":
        subprocess.run(
            [
                "/usr/bin/security",
                "add-generic-password",
                "-U",
                "-s",
                service,
                "-a",
                account,
                "-w",
                secret,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return

    raise RuntimeError(
        "No system keychain available. Set BANDGIT_S3_ACCESS_KEY_ID and "
        "BANDGIT_S3_SECRET_ACCESS_KEY environment variables instead."
    )


def _keychain_delete(service: str, account: str) -> None:
    try:
        import keyring  # type: ignore

        keyring.delete_password(service, account)
        return
    except Exception:
        pass
    if sys.platform == "darwin":
        subprocess.run(
            [
                "/usr/bin/security",
                "delete-generic-password",
                "-s",
                service,
                "-a",
                account,
            ],
            capture_output=True,
            timeout=5,
        )


def save_s3_credentials_keychain(
    access_key_id: str,
    secret_access_key: str,
    profile: str = "default",
) -> None:
    """Persist S3/R2 credentials securely in macOS Keychain under `bandgit.s3`."""
    _keychain_set(KEYCHAIN_SERVICE, f"{profile}:access_key_id", access_key_id.strip())
    _keychain_set(
        KEYCHAIN_SERVICE, f"{profile}:secret_access_key", secret_access_key.strip()
    )


def clear_s3_credentials_keychain(profile: str = "default") -> None:
    _keychain_delete(KEYCHAIN_SERVICE, f"{profile}:access_key_id")
    _keychain_delete(KEYCHAIN_SERVICE, f"{profile}:secret_access_key")


def load_s3_credentials(profile: str = "default") -> S3Credentials | None:
    """Resolve S3/R2 credentials from env vars first, then macOS Keychain."""
    ak = (
        os.environ.get("BANDGIT_S3_ACCESS_KEY_ID")
        or os.environ.get("R2_ACCESS_KEY_ID")
        or os.environ.get("AWS_ACCESS_KEY_ID")
        or ""
    ).strip()
    sk = (
        os.environ.get("BANDGIT_S3_SECRET_ACCESS_KEY")
        or os.environ.get("R2_SECRET_ACCESS_KEY")
        or os.environ.get("AWS_SECRET_ACCESS_KEY")
        or ""
    ).strip()
    st = (
        os.environ.get("BANDGIT_S3_SESSION_TOKEN")
        or os.environ.get("AWS_SESSION_TOKEN")
        or ""
    ).strip()
    if ak and sk:
        return S3Credentials(
            access_key_id=ak,
            secret_access_key=sk,
            session_token=st,
            source="environment",
        )

    kc_ak = _keychain_get(KEYCHAIN_SERVICE, f"{profile}:access_key_id")
    kc_sk = _keychain_get(KEYCHAIN_SERVICE, f"{profile}:secret_access_key")
    if kc_ak and kc_sk:
        return S3Credentials(
            access_key_id=kc_ak,
            secret_access_key=kc_sk,
            source="keychain",
        )

    return None
