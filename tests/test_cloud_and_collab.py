"""Tests for cloud storage (SigV4 S3 signing, local object store, GitHub metadata sync,
lazy fetch, prune) and lock-based collaboration."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bandgit.cloud.credentials import S3Credentials
from bandgit.cloud.s3 import S3ObjectStore
from bandgit.cloud.sync import CloudSync
from bandgit.collab import LockError, LockManager
from bandgit.config import find_git_binary
from bandgit.repo import BandRepo
from tests.test_repo import make_synthetic_band


def test_s3_sigv4_request_signing() -> None:
    creds = S3Credentials(
        access_key_id="AKIAEXAMPLEKEY",
        secret_access_key="supersecretkey1234567890",
        source="env",
    )
    client = S3ObjectStore(
        endpoint="https://acct.r2.cloudflarestorage.com",
        bucket="my-garageband-chunks",
        credentials=creds,
        region="auto",
        prefix="chunks",
    )
    cid = "a" * 64
    req = client._sign_request("PUT", f"/{client.bucket}/{client._object_key(cid)}", payload=b"abc")
    auth = req.get_header("Authorization")
    assert auth is not None
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIAEXAMPLEKEY/")
    assert "/auto/s3/aws4_request" in auth
    assert "Signature=" in auth


def test_cloud_push_clone_lazy_fetch_prune_and_locks(tmp_path: Path) -> None:
    git = find_git_binary()
    bare_git = tmp_path / "remote_meta.git"
    subprocess.run([git, "init", "--bare", "-b", "main", str(bare_git)], check=True, capture_output=True)
    cloud_bucket = tmp_path / "cloud_r2_bucket"

    # User A initializes project, configures remote, pushes
    band_a = make_synthetic_band(tmp_path / "alice" / "track.band", bpm=120.0, vol_byte=120)
    repo_a, c1 = BandRepo.init(band_a, message="Initial stems")
    assert c1 is not None
    sync_a = CloudSync(repo_a)
    sync_a.configure_remote(git_url=str(bare_git), local_storage=cloud_bucket)
    push_res = sync_a.push()
    assert push_res["meta_pushed"] is True
    assert push_res["uploaded_chunks"] >= 4

    # User A can prune local audio chunks after verifying cloud backup!
    prune_res = sync_a.prune_local_audio(keep_head=False)
    assert prune_res["removed_chunks"] >= 2
    assert prune_res["freed_bytes"] > 0

    # User B clones with --light (lazy fetch: ONLY required Lead.wav downloaded, NOT UnusedTake.wav!)
    repo_b, clone_info = CloudSync.clone_from_remote(
        git_url=str(bare_git),
        dest_dir=tmp_path / "bob",
        light=True,
    )
    assert clone_info["skipped_audio"] == 1
    assert (repo_b.band_path / "Media/Audio Files/Lead.wav").is_file()
    assert not (repo_b.band_path / "Media/Audio Files/UnusedTake.wav").exists()

    # Collaboration locks: User A acquires lock
    lm_a = LockManager(repo_a)
    lm_b = LockManager(repo_b)
    lock_a = lm_a.acquire(message="Mixing drums", owner="alice")
    assert lock_a.owner == "alice"

    # User B tries to acquire lock -> blocked!
    with pytest.raises(LockError, match="locked by 'alice'"):
        lm_b.acquire(message="Recording guitar", owner="bob")

    # User B sees who holds the lock
    seen = lm_b.current_lock(pull_first=True)
    assert seen is not None
    assert seen.owner == "alice"
    assert seen.message == "Mixing drums"

    # User A edits & checks in (snapshot + push + unlock)
    make_synthetic_band(band_a, bpm=122.0, vol_byte=105)
    ci = lm_a.checkin(message="Drums mixed", owner="alice")
    assert ci["commit"] is not None
    assert ci["released_lock"] is not None

    # Now User B checks out with lock -> pulls Alice's mix and acquires lock!
    co = lm_b.checkout_lock(message="Vocals pass", owner="bob", light=True)
    assert co["lock"].owner == "bob"
    assert repo_b.head_commit_id() == ci["commit"].id


def test_global_default_remote_inherited_on_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bandgit.config import RemoteConfig, save_global_default_remote

    cfg_file = tmp_path / "global_config.json"
    monkeypatch.setenv("BANDGIT_GLOBAL_CONFIG", str(cfg_file))

    save_global_default_remote(
        RemoteConfig(
            storage_type="s3",
            s3_endpoint="https://acct.r2.cloudflarestorage.com",
            s3_bucket="shared-gb-chunks",
            s3_region="auto",
            s3_prefix="chunks",
        )
    )

    band = make_synthetic_band(tmp_path / "fresh.band")
    repo, _ = BandRepo.init(band, message="Zero-config init")
    assert repo.config.remote.storage_type == "s3"
    assert repo.config.remote.s3_endpoint == "https://acct.r2.cloudflarestorage.com"
    assert repo.config.remote.s3_bucket == "shared-gb-chunks"
    assert repo.config.remote.git_url == ""
