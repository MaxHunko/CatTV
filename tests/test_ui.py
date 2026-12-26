"""HTTP tests with explicit diagnostic fixtures; no synthetic prey shipped."""
import io
import json
import tempfile
import shutil
import subprocess
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw
from cat_tv import engine
from cat_tv.ui import create_server


class LocalStudioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.root = root
        prey = root / "assets" / "prey" / "diagnostic"
        scene = root / "assets" / "scenes" / "diagnostic"
        prey.mkdir(parents=True)
        scene.mkdir(parents=True)
        # Use the actual approved brand assets for publication tests.
        brand = Path(__file__).resolve().parents[1] / "assets" / "brand"
        if brand.is_dir():
            shutil.copytree(brand, root / "assets" / "brand")
        clips = {}
        for name in ("walk", "run", "idle"):
            dirs = {}
            for d in range(8):
                folder = prey / name / str(d)
                folder.mkdir(parents=True)
                p = folder / "000.png"
                img = Image.new("RGBA", (64, 64))
                ImageDraw.Draw(img).ellipse((8, 12, 56, 52), fill=(210, 70, 30, 255))
                img.save(p)
                dirs[str(d)] = [p.relative_to(prey).as_posix()]
            clips[name] = dirs
        (prey / "meta.json").write_text(json.dumps(
            {"id": "diagnostic", "label": "Diagnostic only", "fps": 24,
             "directions": 8, "clips": clips, "shadow": False}
        ), encoding="utf-8")
        other = prey.parent / "diagnostic_alt"
        shutil.copytree(prey, other)
        other_meta = json.loads((other / "meta.json").read_text(encoding="utf-8"))
        other_meta.update(id="diagnostic_alt", label="Diagnostic alternate")
        (other / "meta.json").write_text(json.dumps(other_meta), encoding="utf-8")
        Image.new("RGB", (320, 180), (150, 162, 160)).save(scene / "background.png")
        Image.new("RGB", (160, 90), (150, 162, 160)).save(scene / "thumbnail.jpg")
        (scene / "scene.json").write_text(json.dumps(
            {"id": "diagnostic", "label": "Diagnostic only",
             "background": "background.png"}
        ), encoding="utf-8")
        cls.cfg = dict(width=320, height=180, fps=30,
                       duration_seconds=.4, seed=123, prey_id="diagnostic",
                       scene_id="diagnostic", size_fraction=.1, speed=1.,
                       density=1., contrast="natural", sound_enabled=False)
        cls.server = create_server(root, 0)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.studio.shutdown()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.tmp.cleanup()

    def req(self, path, data=None, headers=None):
        h = headers or {}
        if data is not None:
            h = {"Content-Type": "application/json", **h}
            data = json.dumps(data).encode()
        return urlopen(Request(self.url+path, data=data, headers=h), timeout=20)

    def js(self, path, data=None):
        with self.req(path, data) as response:
            return json.loads(response.read())

    def test_html_assets_frame(self):
        with self.req("/") as response:
            markup=response.read().decode("utf-8")
            self.assertIn("CAT FIELD LAB", markup)
            self.assertIn('id="prey-mode"', markup)
            self.assertIn('id="species-interval"', markup)
            self.assertIn('id="intro" type="number" min="0" max="30" step="0.5" value="1"', markup)
            self.assertIn('id="outro" type="number" min="0" max="30" step="0.5" value="7"', markup)
            self.assertIn('id="sound" role="switch" checked', markup)
            self.assertIn('id="compute-backend"><option value="auto" selected', markup)
            self.assertIn('name="prey_count" value="2" checked', markup)
            self.assertIn('id="duration" type="number" min="0.1" step="any" value="20"', markup)
        self.assertEqual(self.js("/api/assets")["prey"][0]["id"], "diagnostic")
        with self.req("/scene-thumb/diagnostic.jpg") as response:
            self.assertEqual(response.headers.get_content_type(), "image/jpeg")
            self.assertEqual(Image.open(io.BytesIO(response.read())).size, (160, 90))
        with self.assertRaises(HTTPError) as cm:
            self.req("/scene-thumb/nope.jpg")
        self.assertEqual(cm.exception.code, 404)
        with self.req("/api/frame", {"settings": self.cfg, "seconds": 0.15}) as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
            self.assertEqual(Image.open(io.BytesIO(response.read())).size, (320, 180))
        with self.assertRaises(HTTPError) as cm:
            self.req("/api/frame", {"settings": {**self.cfg, "compute_backend": "invalid"}, "seconds": 0.15})
        self.assertIn(cm.exception.code, (400, 409))
        with self.assertRaises(HTTPError) as cm:
            self.req("/../engine.py")
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(HTTPError) as cm:
            self.req("/api/assets", headers={"Origin": "https://elsewhere.example"})
        self.assertEqual(cm.exception.code, 403)


    def test_auto_falls_back_without_hardware_and_forced_gpu_fails(self):
        try:
            engine.find_ffmpeg(self.root)
        except engine.EngineError:
            self.skipTest("FFmpeg unavailable")
        # Simulate missing GPU without touching the actual driver or user's job.
        with patch.object(engine, "probe_nvenc", return_value=(False, "diagnostic NVENC unavailable")), patch.dict("sys.modules", {"cat_tv.gpu_compositor": None}):
            for mode, expected in (("auto", "complete"), ("gpu", "error")):
                job = self.js("/api/render", {"settings": {**self.cfg, "compute_backend": mode}, "kind": "final"})
                deadline = time.monotonic() + 45
                while job["status"] == "running" and time.monotonic() < deadline:
                    time.sleep(.1)
                    job = self.js("/api/job/"+job["id"])
                self.assertEqual(job["status"], expected, job)
                self.assertEqual(job["compute_backend"], mode)
                if mode == "auto":
                    self.assertEqual(job["render_backend"], "cpu")
                    self.assertEqual(job["encoder_backend"], "libx264")
                    self.assertTrue(any("diagnostic NVENC unavailable" in t for t in job["backend_notes"]))
                else:
                    self.assertIn("NVENC", job["error"])
                    self.assertNotIn("video", job)

    def test_publication_refresh_and_thumbnail(self):
        settings={**self.cfg,"prey_ids":["diagnostic","diagnostic_alt"],"duration_seconds":1200}
        options={"episode_number":12,"language":"en","cover_prey_ids":["diagnostic"],
                 "thumbnail_title":"CAT TV", "thumbnail_subtitle":"", "accent_preset":"lime"}
        metadata=self.js("/api/publication/refresh",{"settings":settings,"options":options})
        self.assertIn("CatTVWall #012",metadata["title"])
        self.assertIn("#CatTVOnTheWall",metadata["description"])
        self.assertEqual(metadata["cover_prey_ids"],["diagnostic"])
        self.assertEqual(metadata["thumbnail_subtitle"],"")
        with self.req("/api/publication/thumbnail",{"settings":settings,"options":options}) as response:
            data=response.read()
            self.assertEqual(response.headers.get_content_type(),"image/jpeg")
            self.assertLess(len(data),2_000_000)
            self.assertEqual(Image.open(io.BytesIO(data)).size,(1280,720))
        with self.assertRaises(HTTPError):
            self.req("/api/publication/refresh",{"settings":settings,"options":{"cover_prey_ids":["not-in-video"]}})

    def test_render_and_range(self):
        try:
            engine.find_ffmpeg(self.root)
        except engine.EngineError:
            self.skipTest("FFmpeg unavailable")
        job = self.js("/api/render", {"settings": self.cfg, "kind": "final"})
        timeout = time.monotonic() + 45
        while job["status"] == "running" and time.monotonic() < timeout:
            time.sleep(.1)
            job = self.js("/api/job/"+job["id"])
        self.assertEqual(job["status"], "complete", job)
        self.assertTrue(job["thumbnail"], job)
        with self.req(job["video"], headers={"Range": "bytes=0-127"}) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(len(response.read()), 128)
            self.assertTrue(response.headers["Content-Range"].startswith("bytes 0-127/"))
        manifest = self.js(job["manifest"])
        self.assertEqual(manifest["settings"]["seed"], 123)
        self.assertEqual(job["compute_backend"], "auto")
        self.assertIn(job["render_backend"], ("gpu", "cpu"))
        self.assertIn(job["encoder_backend"], ("h264_nvenc", "libx264"))
        self.assertGreater(job["render_fps"], 0)
        self.assertEqual(manifest["result"]["encoder_backend"], job["encoder_backend"])
        self.assertIn("publication", job)
        publication=job["publication"]
        self.assertIn("CatTVWall #001", publication["metadata"]["title"])
        self.assertIn("#CatTVOnTheWall", publication["metadata"]["description"])
        for key in ("thumbnail","json","title","description","tags"):
            with self.req(publication[key]) as response:
                self.assertGreater(len(response.read()), 0)
        self.assertIn("publication", manifest)
        updated=self.js("/api/publication/export/"+job["id"], {
            "settings":self.cfg, "options":{"episode_number":7,"title":"My curated title",
            "description":"My own description","tags":"cats, cat tv",
            "thumbnail_title":"CAT TV","thumbnail_subtitle":"","cover_prey_ids":["diagnostic"]}})
        self.assertIn("My curated title", updated["publication"]["metadata"]["title"])
        self.assertIn("CatTVWall #007", updated["publication"]["metadata"]["title"])
        self.assertIn("My own description", updated["publication"]["metadata"]["description"])
        with self.assertRaises(HTTPError):
            self.req("/api/publication/export/"+job["id"], {"settings":{**self.cfg,"duration_seconds":123},"options":{}})
        silent = subprocess.run([engine.find_ffmpeg(self.root), "-nostdin", "-v", "error",
                                 "-i", str(self.root / "output" / job["id"] / "video.mp4"),
                                 "-map", "0:a:0", "-f", "null", "-"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
        self.assertNotEqual(silent.returncode, 0, "Silent settings must not generate an audio track.")
        with self.req(job["thumbnail"]) as response:
            self.assertEqual(response.headers.get_content_type(), "image/jpeg")
            self.assertEqual(Image.open(io.BytesIO(response.read())).size, (1280,720))

    def test_multi_prey_and_sound(self):
        try:
            engine.find_ffmpeg(self.root)
        except engine.EngineError:
            self.skipTest("FFmpeg unavailable")
        settings = {**self.cfg, "prey_ids": ["diagnostic", "diagnostic_alt"],
                    "prey_count": 3, "activity": "lively", "size_fraction": .16,
                    "sound_enabled": True, "sound_volume": .25,
                    "prey_mode": "sequential", "species_interval_seconds": 120,
                    "intro_seconds": 3, "outro_seconds": 5, "compute_backend": "cpu"}
        with self.req("/api/frame", {"settings": settings, "seconds": 0.15}) as response:
            self.assertEqual(Image.open(io.BytesIO(response.read())).size, (320, 180))
        job = self.js("/api/render", {"settings": settings, "kind": "final"})
        timeout = time.monotonic() + 45
        while job["status"] == "running" and time.monotonic() < timeout:
            time.sleep(.1)
            job = self.js("/api/job/"+job["id"])
        self.assertEqual(job["status"], "complete", job)
        self.assertEqual(job["prey_ids"], ["diagnostic", "diagnostic_alt"])
        self.assertEqual(job["prey_count"], 3)
        self.assertEqual(job["activity"], "lively")
        self.assertEqual(job["compute_backend"], "cpu")
        self.assertEqual(job["render_backend"], "cpu")
        self.assertEqual(job["encoder_backend"], "libx264")
        self.assertTrue(job["sound_enabled"])
        self.assertAlmostEqual(job["sound_volume"], .25)
        self.assertEqual(job["prey_mode"], "sequential")
        self.assertEqual(job["species_interval_seconds"], 120)
        self.assertEqual(job["intro_seconds"], 3)
        self.assertEqual(job["outro_seconds"], 5)
        self.assertTrue(job["pauses_adjusted"])
        self.assertAlmostEqual(job["effective_intro_seconds"], 0)
        self.assertAlmostEqual(job["effective_outro_seconds"], 0)
        manifest = self.js(job["manifest"])
        self.assertEqual(manifest["settings"]["prey_ids"], ["diagnostic", "diagnostic_alt"])
        self.assertTrue(manifest["settings"]["sound_enabled"])
        audio = subprocess.run([engine.find_ffmpeg(self.root), "-nostdin", "-v", "error",
                                "-i", str(self.root / "output" / job["id"] / "video.mp4"),
                                "-map", "0:a:0", "-f", "null", "-"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
        self.assertEqual(audio.returncode, 0, audio.stderr.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()
