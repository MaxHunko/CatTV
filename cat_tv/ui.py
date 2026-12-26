"""Local, single-user Cat TV studio. Standard library HTTP server, no cloud service."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import engine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = Path(__file__).resolve().parent / "web"
MAX_BODY = 32768
JOB_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)\Z")
PUBLIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


def _jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return str(value)


@dataclass
class RenderJob:
    job_id: str
    kind: str
    settings: dict
    folder: Path
    status: str = "running"
    percent: float = 0.0
    message: str = "Подготовка видео…"
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    error: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    manifest: dict = field(default_factory=dict)
    compute_report: dict = field(default_factory=dict)
    thumbnail_ready: bool = False
    publication_options: dict = field(default_factory=dict)
    publication_ready: bool = False
    publication_meta: dict = field(default_factory=dict)
    publication_error: str | None = None

    def snapshot(self) -> dict:
        elapsed = (self.ended or time.monotonic()) - self.started
        eta = None
        if self.status == "running" and 1 < self.percent < 100:
            eta = max(0, elapsed * (100 - self.percent) / self.percent)
        result = {
            "id": self.job_id, "kind": self.kind, "status": self.status,
            "percent": round(self.percent, 1), "message": self.message,
            "error": self.error, "elapsed_seconds": round(elapsed, 1),
            "eta_seconds": round(eta) if eta is not None else None,
            "duration_seconds": self.settings.get("duration_seconds"),
            "fps": self.settings.get("fps"),
            "prey_count": self.settings.get("prey_count", 1),
            "prey_ids": self.settings.get("prey_ids", [self.settings.get("prey_id")]),
            "activity": self.settings.get("activity", "balanced"),
            "prey_mode": self.settings.get("prey_mode", "mixed"),
            "species_interval_seconds": self.settings.get("species_interval_seconds", 180),
            "intro_seconds": self.settings.get("intro_seconds", 1.0),
            "outro_seconds": self.settings.get("outro_seconds", 7.0),
            "effective_intro_seconds": self.settings.get("effective_intro_seconds", self.settings.get("intro_seconds", 1.0)),
            "effective_outro_seconds": self.settings.get("effective_outro_seconds", self.settings.get("outro_seconds", 7.0)),
            "pauses_adjusted": self.settings.get("pauses_adjusted", False),
            "sound_enabled": self.settings.get("sound_enabled", False),
            "sound_volume": self.settings.get("sound_volume", 0.3),
            "resolution": f'{self.settings.get("width")}×{self.settings.get("height")}',
            "settings": _jsonable(self.settings),
            "compute_backend": self.settings.get("compute_backend", "auto"),
            **_jsonable(self.compute_report),
            "publication_error": self.publication_error,
        }
        if self.status == "complete":
            result["video"] = f"/media/{self.job_id}/video.mp4"
            result["manifest"] = f"/media/{self.job_id}/manifest.json"
            if self.thumbnail_ready:
                result["thumbnail"] = f"/media/{self.job_id}/thumbnail.jpg"
            if self.publication_ready:
                prefix = f"/media/{self.job_id}/"
                result["publication"] = {
                    "metadata": _jsonable(self.publication_meta),
                    "thumbnail": prefix + "thumbnail.jpg",
                    "json": prefix + "publication.json",
                    "title": prefix + "title.txt",
                    "description": prefix + "description.txt",
                    "tags": prefix + "tags.txt",
                }
            try:
                result["bytes"] = (self.folder / "video.mp4").stat().st_size
            except OSError:
                pass
        return result


class Studio:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.output = self.root / "output"
        self.output.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.jobs: dict[str, RenderJob] = {}
        self.active_id: str | None = None
        self.last_id: str | None = None
        self.frame_lock = threading.Lock()

    @staticmethod
    def _publication_options(options: Any) -> dict:
        if options is None:
            return {}
        if not isinstance(options, dict):
            raise ValueError("Некорректные параметры публикации.")
        strings = {
            "thumbnail_title": 120, "thumbnail_subtitle": 160,
            "thumbnail_kicker": 160, "episode": 20, "episode_number": 20,
            "language": 10, "palette": 20, "accent_preset": 20,
            "accent_color": 20, "background_color": 20, "text_color": 20,
            "title": 100, "description": 5000, "tags": 2000,
        }
        clean = {}
        for key, value in options.items():
            if key in ("cover_prey_ids", "prey_ids"):
                if not isinstance(value, list) or len(value) > 30 or not all(isinstance(x, str) and len(x) <= 100 for x in value):
                    raise ValueError("Некорректные виды добычи на обложке.")
            elif key == "tags" and isinstance(value, list):
                if len(value) > 100 or not all(isinstance(x, str) and len(x) <= 150 for x in value):
                    raise ValueError("Некорректные теги.")
            elif key in ("episode", "episode_number") and isinstance(value, int) and not isinstance(value, bool):
                if value < 0 or value > 99999999:
                    raise ValueError("Некорректный номер выпуска.")
            elif key in strings:
                if not isinstance(value, str) or len(value) > strings[key]:
                    raise ValueError("Слишком длинный или некорректный текст публикации.")
            else:
                raise ValueError("Неизвестный параметр публикации.")
            clean[key] = value
        return clean

    def publication_refresh(self, raw: dict, options: Any) -> dict:
        from .publishing import build_publication
        settings = engine.validate_settings(raw, self.root)
        return build_publication(self.root, settings, self._publication_options(options))

    def publication_thumbnail(self, raw: dict, options: Any) -> bytes:
        from .publishing import render_thumbnail
        settings = engine.validate_settings(raw, self.root)
        options = self._publication_options(options)
        image = render_thumbnail(self.root, settings, options).convert("RGB")
        for quality in (92, 85, 76, 65, 50):
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=quality, optimize=True)
            data = buffer.getvalue()
            if len(data) <= 2_000_000:
                return data
        raise RuntimeError("Обложка превышает лимит размера файла.")

    def _write_publication(self, job: RenderJob, options: dict) -> None:
        from .publishing import write_publication
        packed = write_publication(self.root, job.settings, options, job.folder)
        for name in ("thumbnail.jpg", "publication.json", "title.txt", "description.txt", "tags.txt"):
            path = job.folder / name
            if not path.is_file() or path.resolve().parent != job.folder.resolve():
                raise RuntimeError("Пакет публикации сформирован не полностью.")
        metadata = packed.get("metadata") if isinstance(packed, dict) else None
        if not isinstance(metadata, dict):
            metadata = json.loads((job.folder / "publication.json").read_text(encoding="utf-8"))
        job.publication_options = dict(options)
        job.publication_meta = metadata
        job.publication_ready = True
        job.publication_error = None
        job.thumbnail_ready = True

    def export_publication(self, job_id: str, raw: dict, options: Any) -> dict:
        settings = engine.validate_settings(raw, self.root)
        clean = self._publication_options(options)
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError("Задача не найдена.")
            if self.active_id or job.status != "complete" or job.kind != "final":
                raise RuntimeError("Пакет можно обновить только для готового полного ролика.")
            if settings != job.settings:
                raise ValueError("Настройки видео изменились. Верните настройки готового ролика или создайте новый.")
            self._write_publication(job, clean)
            job.manifest["publication"] = {
                "metadata": _jsonable(job.publication_meta),
                "thumbnail": "thumbnail.jpg", "json": "publication.json",
                "title": "title.txt", "description": "description.txt", "tags": "tags.txt",
            }
            job.manifest["publication_error"] = None
            job.manifest["thumbnail"] = "thumbnail.jpg"
            manifest = job.folder / "manifest.json"
            temp = manifest.with_suffix(".tmp")
            temp.write_text(json.dumps(job.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, manifest)
            return job.snapshot()

    def submit(self, raw: dict, kind: str, publication: Any = None) -> dict:
        if kind not in {"preview", "final"}:
            raise ValueError("Неизвестный режим.")
        if kind == "preview":
            raw = dict(raw, duration_seconds=20)
        settings = engine.validate_settings(raw, self.root)
        options = self._publication_options(publication) if kind == "final" else {}
        if kind == "final":
            from .publishing import build_publication
            build_publication(self.root, settings, options)
        with self.lock:
            if self.active_id and self.jobs[self.active_id].status == "running":
                raise RuntimeError("Дождитесь завершения текущей генерации или отмените её.")
            if self.frame_lock.locked():
                raise RuntimeError("Дождитесь завершения кадра.")
            job_id = uuid.uuid4().hex
            folder = self.output / job_id
            folder.mkdir(exist_ok=False)
            job = RenderJob(job_id, kind, settings, folder, publication_options=options)
            self.jobs[job_id] = job
            self.active_id = self.last_id = job_id
            threading.Thread(target=self._render, args=(job,), daemon=True,
                             name=f"render-{job_id[:8]}").start()
            return job.snapshot()

    def _render(self, job: RenderJob) -> None:
        media_path = job.folder / "video.mp4"

        def progress(percent, message="", details=None):
            with self.lock:
                job.percent = min(99.9, max(0.0, float(percent)))
                if message:
                    job.message = str(message)
                if isinstance(details, dict):
                    job.compute_report.update({key: details[key] for key in ("render_backend", "encoder_backend", "render_fps", "backend_notes") if key in details})

        try:
            report = engine.render_video(
                self.root, job.settings, media_path, progress=progress,
                cancel=job.cancel_event.is_set
            )
            if isinstance(report, dict):
                with self.lock:
                    job.compute_report.update({key: report[key] for key in ("render_backend", "encoder_backend", "render_fps", "backend_notes") if key in report})
            if job.cancel_event.is_set():
                raise InterruptedError("Генерация отменена.")
            if not media_path.is_file() or media_path.stat().st_size < 100:
                raise RuntimeError("Файл видео не был создан.")
            try:
                # The engine chooses an actual scene frame for the thumbnail.
                from PIL import Image
                candidate = Path(report.get("thumbnail", "")) if isinstance(report, dict) else Path()
                if candidate.is_file() and candidate.resolve().parent == job.folder.resolve():
                    with Image.open(candidate) as source:
                        image = source.convert("RGB")
                else:
                    image = engine.render_frame(self.root, job.settings, min(
                        3.0, float(job.settings.get("duration_seconds", 20))/3)).convert("RGB")
                if image.width > 1280:
                    image.thumbnail((1280, 720))
                image.save(job.folder / "thumbnail.jpg", "JPEG", quality=94)
                job.thumbnail_ready = (job.folder / "thumbnail.jpg").is_file()
            except Exception:
                # The main deliverable is valid; no invented thumbnail is shown.
                job.thumbnail_ready = False
            if job.kind == "final":
                progress(99.5, "Собираем пакет публикации…")
                try:
                    self._write_publication(job, job.publication_options)
                except Exception as exc:
                    # Preserve the successfully encoded video; report the missing pack.
                    job.publication_ready = False
                    job.publication_error = str(exc)[:1200]
            if job.cancel_event.is_set():
                raise InterruptedError("Генерация отменена.")
            manifest_path = job.folder / "manifest.json"
            engine_manifest = Path(report.get("manifest", "")) if isinstance(report, dict) else Path()
            read_manifest = engine_manifest if engine_manifest.is_file() and engine_manifest.resolve().parent == job.folder.resolve() else manifest_path
            if read_manifest.is_file():
                try:
                    existing = json.loads(read_manifest.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    existing = {}
            else:
                existing = {}
            manifest = {
                **(existing if isinstance(existing, dict) else {}),
                "job_id": job.job_id,
                "kind": job.kind,
                "settings": _jsonable(job.settings),
                "result": _jsonable(report),
                "video": "video.mp4",
                "thumbnail": "thumbnail.jpg" if job.thumbnail_ready else None,
                "publication": {
                    "metadata": _jsonable(job.publication_meta),
                    "thumbnail": "thumbnail.jpg", "json": "publication.json",
                    "title": "title.txt", "description": "description.txt", "tags": "tags.txt",
                } if job.publication_ready else None,
                "publication_error": job.publication_error,
            }
            tmp = manifest_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)
            with self.lock:
                job.manifest = manifest
                job.status, job.percent = "complete", 100
                job.message = "Видео готово"
        except Exception as exc:
            # Keep the directory as an honest record, but remove incomplete media.
            for name in ("video.mp4", "thumbnail.jpg"):
                try:
                    (job.folder / name).unlink(missing_ok=True)
                except OSError:
                    pass
            with self.lock:
                if job.cancel_event.is_set() or isinstance(exc, InterruptedError):
                    job.status, job.message = "cancelled", "Генерация отменена"
                else:
                    job.status, job.message = "error", "Не удалось создать видео"
                    job.error = str(exc)[:1600]
        finally:
            with self.lock:
                job.ended = time.monotonic()
                if self.active_id == job.job_id:
                    self.active_id = None

    def cancel(self, job_id: str) -> dict:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError("Задача не найдена.")
            if job.status == "running":
                job.cancel_event.set()
                job.message = "Останавливаем генерацию…"
            return job.snapshot()

    def status(self, job_id: str) -> dict:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError("Задача не найдена.")
            return job.snapshot()

    def current(self) -> dict | None:
        with self.lock:
            job = self.jobs.get(self.active_id or self.last_id or "")
            return job.snapshot() if job else None

    def frame(self, raw: dict, seconds: Any) -> bytes:
        settings = engine.validate_settings(raw, self.root)
        seconds = float(seconds)
        import math
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Укажите корректное время кадра.")
        seconds = min(seconds, max(0.0, float(settings["duration_seconds"]) - 1/float(settings["fps"])))
        with self.lock:
            if self.active_id:
                raise RuntimeError("Сначала завершите текущую генерацию.")
            if not self.frame_lock.acquire(blocking=False):
                raise RuntimeError("Кадр уже создаётся.")
        try:
            image = engine.render_frame(self.root, settings, seconds)
            stream = io.BytesIO()
            image.convert("RGB").save(stream, "PNG")
            return stream.getvalue()
        finally:
            self.frame_lock.release()

    def shutdown(self):
        with self.lock:
            for job in self.jobs.values():
                if job.status == "running":
                    job.cancel_event.set()


class StudioServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, studio: Studio):
        self.studio = studio
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: StudioServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("CAT_TV_HTTP_LOG") == "1":
            super().log_message(fmt, *args)

    def _local(self) -> bool:
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{self.server.server_port}",
                        f"localhost:{self.server.server_port}"}:
            self.close_connection = True
            self._json(403, {"error": "Локальный доступ."})
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://127.0.0.1:{self.server.server_port}",
                                    f"http://localhost:{self.server.server_port}"}:
            self.close_connection = True
            self._json(403, {"error": "Запрос с другого сайта отклонён."})
            return False
        return True

    def _headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")

    def _bytes(self, code: int, content: bytes, mime: str):
        self.send_response(code)
        self._headers()
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, code: int, obj):
        self._bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _body(self):
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise ValueError("Ожидается JSON.")
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0 or n > MAX_BODY:
            raise ValueError("Некорректный размер запроса.")
        obj = json.loads(self.rfile.read(n).decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("Некорректный запрос.")
        return obj

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._local():
            return
        route = urlsplit(self.path).path
        try:
            if route in PUBLIC_FILES:
                name, mime = PUBLIC_FILES[route]
                self._bytes(200, (WEB_ROOT / name).read_bytes(), mime)
            elif route == "/favicon.ico":
                self._bytes(204, b"", "image/x-icon")
            elif route == "/api/assets":
                self._json(200, engine.available_assets(self.server.studio.root))
            elif re.fullmatch(r"/scene-thumb/[A-Za-z0-9_-]{1,100}\.jpg", route):
                ident = route.rsplit("/", 1)[1][:-4]
                root = self.server.studio.root
                allowed = {item["id"] for item in engine.available_assets(root).get("scenes", [])}
                folder = root / "assets" / "scenes" / ident
                thumb = folder / "thumbnail.jpg"
                if ident not in allowed or not thumb.is_file() or thumb.resolve().parent != folder.resolve():
                    self._json(404, {"error": "Превью фона не найдено."})
                else:
                    self._bytes(200, thumb.read_bytes(), "image/jpeg")
            elif route == "/api/current":
                self._json(200, {"job": self.server.studio.current()})
            elif re.fullmatch(r"/api/job/[0-9a-f]{32}", route):
                self._json(200, self.server.studio.status(route.rsplit("/", 1)[1]))
            elif route.startswith("/media/"):
                self._serve_media(route)
            else:
                self._json(404, {"error": "Страница не найдена."})
        except KeyError:
            self._json(404, {"error": "Задача не найдена."})
        except Exception as exc:
            self._json(500, {"error": str(exc)[:1200]})

    def do_POST(self):
        if not self._local():
            return
        route = urlsplit(self.path).path
        try:
            body = self._body()
            if route == "/api/frame":
                if not isinstance(body.get("settings"), dict):
                    raise ValueError("Не указаны настройки.")
                self._bytes(200, self.server.studio.frame(body["settings"], body.get("seconds", 3)), "image/png")
            elif route == "/api/render":
                if not isinstance(body.get("settings"), dict):
                    raise ValueError("Не указаны настройки.")
                self._json(202, self.server.studio.submit(body["settings"], body.get("kind", "final"), body.get("publication")))
            elif route in {"/api/publication/refresh", "/api/publication/thumbnail"}:
                if not isinstance(body.get("settings"), dict):
                    raise ValueError("Не указаны настройки.")
                if route.endswith("/refresh"):
                    self._json(200, self.server.studio.publication_refresh(body["settings"], body.get("options")))
                else:
                    self._bytes(200, self.server.studio.publication_thumbnail(body["settings"], body.get("options")), "image/jpeg")
            elif re.fullmatch(r"/api/publication/export/[0-9a-f]{32}", route):
                if not isinstance(body.get("settings"), dict):
                    raise ValueError("Не указаны настройки.")
                self._json(200, self.server.studio.export_publication(route.rsplit("/", 1)[1], body["settings"], body.get("options")))
            elif re.fullmatch(r"/api/cancel/[0-9a-f]{32}", route):
                self._json(200, self.server.studio.cancel(route.rsplit("/", 1)[1]))
            else:
                self._json(404, {"error": "Страница не найдена."})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)[:1200]})
        except KeyError:
            self._json(404, {"error": "Задача не найдена."})
        except RuntimeError as exc:
            self._json(409, {"error": str(exc)[:1200]})
        except Exception as exc:
            self._json(500, {"error": str(exc)[:1200]})

    def _serve_media(self, path: str):
        parts = path.split("/")
        if len(parts) != 4:
            self._json(404, {"error": "Файл не найден."})
            return
        _, _, job_id, filename = parts
        allowed = {"video.mp4": "video/mp4", "thumbnail.jpg": "image/jpeg",
                   "manifest.json": "application/json; charset=utf-8",
                   "publication.json": "application/json; charset=utf-8",
                   "title.txt": "text/plain; charset=utf-8",
                   "description.txt": "text/plain; charset=utf-8",
                   "tags.txt": "text/plain; charset=utf-8"}
        if not JOB_ID_RE.fullmatch(job_id) or filename not in allowed:
            self._json(404, {"error": "Файл не найден."})
            return
        studio = self.server.studio
        with studio.lock:
            job = studio.jobs.get(job_id)
            if job is None or job.status != "complete" or (filename in {"publication.json", "title.txt", "description.txt", "tags.txt"} and not job.publication_ready):
                self._json(404, {"error": "Файл не найден."})
                return
            file = job.folder / filename
            if not file.is_file() or file.resolve().parent != job.folder.resolve():
                self._json(404, {"error": "Файл не найден."})
                return
        size = file.stat().st_size
        first, last, code = 0, size - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            match = RANGE_RE.fullmatch(range_header)
            valid = bool(match and size > 0)
            if valid:
                a, b = match.groups()
                if a:
                    first = int(a)
                    last = min(int(b), size - 1) if b else size - 1
                    valid = first <= last and first < size
                elif b and int(b) > 0:
                    first, last = max(0, size - int(b)), size - 1
                else:
                    valid = False
            if not valid:
                self.send_response(416)
                self._headers()
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        count = max(0, last - first + 1)
        self.send_response(code)
        self._headers()
        self.send_header("Content-Type", allowed[filename])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(count))
        if code == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with file.open("rb") as fp:
                fp.seek(first)
                while count:
                    chunk = fp.read(min(count, 256 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    count -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def create_server(root: Path = PROJECT_ROOT, port: int = 8765) -> StudioServer:
    return StudioServer(("127.0.0.1", port), Studio(root))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Запустить локальную студию Cat TV.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    args = parser.parse_args(argv)
    try:
        server = create_server(args.root, args.port)
    except OSError as exc:
        print(f"Порт {args.port} занят или недоступен: {exc}. Запустите с --port 8766.")
        return 2
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Cat Field Lab: {url}\nЧтобы остановить, нажмите Ctrl+C.")
    if not args.no_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\nCat Field Lab: остановка…")
    finally:
        server.studio.shutdown()
        # Give the render loop a few seconds to terminate its encoder.
        deadline = time.monotonic() + 5
        while server.studio.active_id and time.monotonic() < deadline:
            time.sleep(0.1)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
