"""Publication metadata limits, branded thumbnail and editable local files."""
from pathlib import Path
import tempfile
import unittest
from PIL import Image
from cat_tv.engine import available_assets, validate_settings, EngineError
from cat_tv.publishing import build_publication, render_thumbnail, write_publication, _tag_count


class PublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root=Path(__file__).resolve().parent.parent
        catalog=available_assets(cls.root)
        prey={x["id"] for x in catalog["prey"]}
        scenes={x["id"] for x in catalog["scenes"]}
        if not {"black_rat","pigeon","honey_bee"}<=prey or "sand_01" not in scenes:
            raise unittest.SkipTest("Installed Cat TV prey/background assets absent.")
        cls.cfg=validate_settings({
            "prey_ids":["black_rat","pigeon","honey_bee"],"scene_id":"sand_01",
            "duration_seconds":1200,"prey_count":2,"seed":19,"activity":"lively",
            "fps":60,"sound_enabled":True,"speed":1.2,"prey_mode":"sequential",
        },cls.root)

    def test_metadata_exact_limits_and_sources(self):
        p=build_publication(self.root,self.cfg,{"episode_number":17})
        self.assertTrue(p["title"].endswith("| CatTVWall #017"))
        self.assertEqual(p["title"],"Rat, Pigeon & Bee Cat TV | CatTVWall #017")
        self.assertLessEqual(len(p["title"]),100)
        self.assertLessEqual(len(p["description"].encode("utf8")),5000)
        self.assertLessEqual(_tag_count(p["tags"]),500)
        self.assertIn("#CatTVWall",p["description"])
        self.assertIn("#CatTVOnTheWall",p["description"])
        self.assertIn("https://www.youtube.com/@CatTVOnTheWall",p["description"])
        self.assertNotIn("Length:",p["description"])
        self.assertNotIn("1.2x",p["description"])
        self.assertNotIn("Sequential",p["description"])
        self.assertTrue(p["description"].endswith(" ".join(p["hashtags"])))
        self.assertIn("#RatVideoForCats",p["description"])
        self.assertIn("#BeeVideoForCats",p["description"])
        self.assertIn("#BirdVideoForCats",p["description"])
        self.assertIn("Black Rat (Free download)",p["description"])
        self.assertIn("Animated Bee",p["description"])
        self.assertIn("Pigeon #1",p["description"])
        self.assertIn("https://skfb.ly/oQsJv",p["description"])
        self.assertNotIn("CC0",p["description"])
        self.assertNotIn(p["tags_csv"],p["description"])
        self.assertEqual({x["id"] for x in p["credits"] if x["kind"]=="prey"},set(self.cfg["prey_ids"]))
        self.assertTrue(any(x["kind"]=="scene" for x in p["credits"]))
        self.assertTrue(any(x["kind"]=="audio" for x in p["credits"]))

    def test_override_and_utf8_budget(self):
        p=build_publication(self.root,self.cfg,{"episode_number":"09","language":"uk",
            "thumbnail_title":"МОЄ ПРЕВ'Ю","thumbnail_subtitle":"","cover_prey_ids":["pigeon"],
            "title":"Very long human title " * 8,
            "description":"Українське слово "*500,
            "tags":["a tag with spaces"]+["test word "+str(i)*12 for i in range(60)]})
        self.assertEqual(p["episode_number"],9)
        self.assertEqual(p["thumbnail_subtitle"],"")
        self.assertEqual(p["cover_prey_ids"],["pigeon"])
        self.assertLessEqual(len(p["title"]),100)
        self.assertTrue(p["title"].endswith("| CatTVWall #009"))
        self.assertLessEqual(p["description_bytes"],5000)
        self.assertLessEqual(p["tags_count"],500)
        self.assertIn("Asset credits:",p["description"])
        # Refreshing generated text must not duplicate legal credits/hashtags.
        repeated=build_publication(self.root,self.cfg,{"episode_number":9,"language":"uk",
            "title":p["title"],"description":p["description"],"tags":p["tags"]})
        self.assertEqual(repeated["description"].count("Asset credits:"),1)
        self.assertEqual(repeated["description"].count("#CatTVWall"),1)
        self.assertEqual(repeated["title"],p["title"])
        self.assertEqual(repeated["description"],p["description"])
        manual=build_publication(self.root,self.cfg,{"description":"My own text.\n\n#CustomCat"})
        self.assertIn("My own text.\n\n#CustomCat",manual["description"])
        for lang in ("en","uk","ru"):
            localized=build_publication(self.root,self.cfg,{"language":lang})
            self.assertIn("Asset credits:",localized["description"])
            self.assertNotIn("Length:",localized["description"])
        with self.assertRaises(EngineError):
            build_publication(self.root,self.cfg,{"cover_prey_ids":["not-selected"]})
        with self.assertRaises(EngineError):
            build_publication(self.root,self.cfg,{"accent_color":"red"})

    def test_actual_cover_and_job_pack(self):
        opts={"episode_number":7,"palette":"cyan","cover_prey_ids":["black_rat","pigeon","honey_bee"]}
        img=render_thumbnail(self.root,self.cfg,opts)
        self.assertEqual(img.mode,"RGB")
        self.assertEqual(img.size,(1280,720))
        self.assertEqual(img.tobytes(),render_thumbnail(self.root,self.cfg,opts).tobytes())
        uk=render_thumbnail(self.root,self.cfg,{**opts,"palette":"blue","language":"uk"})
        self.assertNotEqual(img.tobytes(),uk.tobytes())
        with tempfile.TemporaryDirectory(prefix="cattv-publication-test-") as folder:
            result=write_publication(self.root,self.cfg,opts,Path(folder))
            self.assertLess(Path(result["thumbnail"]).stat().st_size,2_000_000)
            with Image.open(result["thumbnail"]) as actual:
                self.assertEqual(actual.size,(1280,720))
                self.assertEqual(actual.format,"JPEG")
            for key in ("publication","title_file","description_file","tags_file","credits_file"):
                self.assertTrue(Path(result[key]).is_file())
            self.assertEqual(Path(result["title_file"]).read_text(encoding="utf8"),result["metadata"]["title"])
            self.assertEqual(Path(result["description_file"]).read_text(encoding="utf8"),result["metadata"]["description"])
            self.assertLessEqual(Path(result["description_file"]).stat().st_size,5000)


if __name__=="__main__":
    unittest.main()

