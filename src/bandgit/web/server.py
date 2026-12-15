"""Zero-dependency local HTTP server & testable API app for bandgit's Web Diff & HUD."""

from __future__ import annotations

import json
import mimetypes
import tempfile
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..cloud.sync import CloudSync
from ..collab import LockError, LockManager
from ..repo import BandRepo

_INDEX_HTML_PATH = Path(__file__).parent / "index.html"


class BandGitWebApp:
    """Protocol-independent request dispatcher shared by HTTP server and tests."""

    def __init__(self, repo: BandRepo) -> None:
        self.repo = repo
        self.bounce_cache_dir = Path(tempfile.mkdtemp(prefix="bandgit_web_bounces_"))
        self.lock_mgr = LockManager(repo)
        self.sync = CloudSync(repo)

    def _cloud_fetcher(self):
        if not self.repo.config.remote.storage_type:
            return None
        return lambda cid: self.sync.fetch_chunks([cid])

    def handle_get(self, raw_path: str) -> tuple[int, str, bytes]:
        parsed = urllib.parse.urlparse(raw_path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                return 200, "text/html; charset=utf-8", _INDEX_HTML_PATH.read_bytes()

            if path == "/api/status":
                head_id = self.repo.head_commit_id()
                wd = self.repo.working_diff()
                lock = self.lock_mgr.current_lock(pull_first=False)
                return self._json(
                    {
                        "project_name": self.repo.config.project_name,
                        "band_path": str(self.repo.band_path),
                        "branch": self.repo.current_branch() or "detached",
                        "head": head_id,
                        "branches": self.repo.list_branches(),
                        "working_diff": wd.to_dict(),
                        "lock": lock.to_dict() if lock else None,
                        "stats": self.repo.storage_stats(),
                        "garageband_open": self.repo.is_garageband_open(),
                    }
                )

            if path == "/api/commits":
                milestones_only = qs.get("milestones", ["0"])[0] in ("1", "true")
                branch = qs.get("branch", ["HEAD"])[0]
                commits = self.repo.log(ref=branch, limit=200, milestones_only=milestones_only)
                return self._json(
                    {
                        "commits": [
                            {
                                "id": c.id,
                                "short_id": c.id[:8],
                                "parent": c.parent,
                                "branch": c.branch,
                                "author": c.author,
                                "timestamp": c.timestamp,
                                "message": c.message,
                                "kind": c.kind,
                                "diff_summary": c.diff_summary,
                                "bpm": c.bundle_meta.bpm,
                                "key": f"{c.bundle_meta.song_key} {c.bundle_meta.song_gender_key}".strip(),
                                "tracks": [t.to_dict() for t in c.project_state.tracks],
                                "has_bounce": c.bounce is not None,
                                "bounce_filename": c.bounce.filename if c.bounce else None,
                                "bounce_metrics": (
                                    c.bounce.metrics.to_dict()
                                    if (c.bounce and c.bounce.metrics)
                                    else None
                                ),
                            }
                            for c in commits
                        ]
                    }
                )

            if path == "/api/diff":
                ref_a = qs.get("a", [""])[0] or None
                ref_b = qs.get("b", [""])[0] or None
                if ref_b == "working":
                    ref_b = None
                diff = self.repo.diff(ref_a, ref_b)
                tracks_a = (
                    [t.to_dict() for t in self.repo.get_commit(ref_a).project_state.tracks]
                    if ref_a
                    else []
                )
                tracks_b = (
                    [t.to_dict() for t in self.repo.get_commit(ref_b).project_state.tracks]
                    if ref_b
                    else []
                )
                payload = diff.to_dict()
                payload["tracks_a"] = tracks_a
                payload["tracks_b"] = tracks_b
                return self._json(payload)

            if path.startswith("/api/bounce/"):
                ref = path[len("/api/bounce/") :]
                commit = self.repo.get_commit(ref)
                out = self.repo.materialize_bounce(
                    commit, self.bounce_cache_dir, fetch_missing=self._cloud_fetcher()
                )
                if not out or not out.is_file():
                    return self._json({"error": "No bounce attached to this commit"}, status=404)
                ctype = mimetypes.guess_type(out.name)[0] or "audio/wav"
                return 200, ctype, out.read_bytes()

            return self._json({"error": "Not found"}, status=404)
        except Exception as exc:
            return self._json({"error": str(exc)}, status=400)

    def handle_post(self, raw_path: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
        path = urllib.parse.urlparse(raw_path).path
        try:
            if path == "/api/snapshot":
                msg = str(body.get("message", "")).strip()
                kind = str(body.get("kind", "milestone"))
                c = self.repo.snapshot(message=msg, kind=kind)
                if c is None:
                    return self._json({"created": False, "message": "No changes since HEAD"})
                return self._json({"created": True, "commit_id": c.id, "message": c.message})

            if path == "/api/restore":
                ref = str(body.get("ref", "")).strip()
                if not ref:
                    raise ValueError("Missing 'ref'")
                res = self.repo.restore(
                    ref, safety_backup=True, fetch_missing=self._cloud_fetcher()
                )
                return self._json({"ok": True, **res})

            if path == "/api/lock":
                msg = str(body.get("message", ""))
                info = self.lock_mgr.acquire(message=msg)
                return self._json({"ok": True, "lock": info.to_dict()})

            if path == "/api/unlock":
                force = bool(body.get("force", False))
                self.lock_mgr.release(force=force)
                return self._json({"ok": True})

            if path == "/api/branch":
                name = str(body.get("name", "")).strip()
                switch = bool(body.get("switch", True))
                cid = self.repo.create_branch(name, switch=switch)
                return self._json({"ok": True, "branch": name, "commit_id": cid})

            if path == "/api/sync":
                prune = bool(body.get("prune", True))
                push_res = self.sync.push()
                prune_res: dict[str, Any] = {}
                if prune and self.repo.config.remote.storage_type:
                    prune_res = self.sync.prune_local_audio(keep_head=False)
                return self._json({"ok": True, "push": push_res, "prune": prune_res})

            return self._json({"error": "Not found"}, status=404)
        except LockError as exc:
            return self._json({"error": str(exc)}, status=409)
        except Exception as exc:
            return self._json({"error": str(exc)}, status=400)

    @staticmethod
    def _json(payload: Any, status: int = 200) -> tuple[int, str, bytes]:
        return status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")


def create_server(
    repo: BandRepo,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the bandgit visual diff & HUD API."""
    app = BandGitWebApp(repo)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            status, ctype, data = app.handle_get(self.path)
            range_hdr = self.headers.get("Range")
            if status == 200 and self.path.startswith("/api/bounce/") and range_hdr and range_hdr.startswith("bytes="):
                start_s, _, end_s = range_hdr[6:].partition("-")
                start = int(start_s) if start_s else 0
                end = min(int(end_s) if end_s else len(data) - 1, len(data) - 1)
                chunk = data[start : end + 1]
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return

            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            status, ctype, data = app.handle_post(self.path, body)
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer((host, port), Handler)


def serve_web(
    repo: BandRepo,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    server = create_server(repo, host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"bandgit web UI running at {url}  (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
