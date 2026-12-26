"""Synthetic diagnostic fixtures validate mechanics, not prey visuals."""
import json
import math
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import sys
from pathlib import Path

from PIL import Image, ImageDraw
from cat_tv.engine import (
    available_assets, validate_settings, render_frame, render_video,
    EngineError, RenderCancelled, Renderer, find_ffmpeg, _visible_rect, _rect_overlap,
    _prepare_backends, probe_nvenc, _NVENC_CACHE,
)


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        prey=self.root/'assets'/'prey'/'diagnostic'
        scene=self.root/'assets'/'scenes'/'diagnostic'
        prey.mkdir(parents=True);scene.mkdir(parents=True)
        clips={}
        for clip in ('walk','run','idle'):
            clips[clip]={}
            for d in range(8):
                folder=prey/clip/str(d)
                folder.mkdir(parents=True)
                imgs=[]
                for i in range(3):
                    img=Image.new('RGBA',(64,64))
                    # Explicit synthetic unit-test shape, never used as real prey.
                    ImageDraw.Draw(img).rectangle((12+i,18,52,46+i),fill=(230,90,30,255))
                    p=folder/f'{i}.png';img.save(p)
                    imgs.append(p.relative_to(prey).as_posix())
                clips[clip][str(d)]=imgs
        (prey/'meta.json').write_text(json.dumps({'id':'diagnostic','label':'Diagnostic',
            'directions':8,'fps':24,'clips':clips,'shadow':False}),encoding='utf-8')
        Image.new('RGB',(320,180),(150,160,170)).save(scene/'background.png')
        (scene/'scene.json').write_text(json.dumps({'id':'diagnostic','label':'Test',
            'background':'background.png'}),encoding='utf-8')
        self.cfg={'width':320,'height':180,'fps':24,'duration_seconds':.5,'seed':123,
                  'size_fraction':.10,'prey_id':'diagnostic','scene_id':'diagnostic',
                  'intro_seconds':0,'outro_seconds':0,'sound_enabled':False,'prey_count':1,'compute_backend':'cpu'}

    def tearDown(self):
        self.tmp.cleanup()

    def test_catalog_validate(self):
        self.assertEqual(available_assets(self.root)['prey'][0]['id'],'diagnostic')
        self.assertEqual(validate_settings(self.cfg,self.root)['speed'],1.)
        for changes in ({'width':321},{'fps':31},{'seed':True},
                        {'duration_seconds':float('nan')},{'density':0},{'scene_id':'../bad'}):
            with self.assertRaises(EngineError):
                validate_settings({**self.cfg,**changes}, self.root)

    def test_frame_reproducibility(self):
        cfg={**self.cfg,'duration_seconds':20}
        t=Renderer(self.root,validate_settings(cfg,self.root)).timeline.representative_time()
        a=render_frame(self.root,cfg,t)
        b=render_frame(self.root,cfg,t)
        self.assertEqual(a.mode,'RGB')
        self.assertEqual(a.size,(320,180))
        self.assertEqual(a.tobytes(),b.tobytes())
        self.assertGreater(len(a.getcolors(20000)),1)
        c=render_frame(self.root,{**cfg,'seed':999},t)
        self.assertNotEqual(a.tobytes(),c.tobytes())

    def test_cfr_encode_and_cancel(self):
        try: find_ffmpeg(self.root)
        except EngineError: self.skipTest('FFmpeg unavailable')
        out=self.root/'render'/'output.mp4'
        progress=[]
        result=render_video(self.root,self.cfg,out,lambda p,s:progress.append(p))
        self.assertEqual(result['frames'],12)
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size,500)
        self.assertTrue(Path(result['thumbnail']).is_file())
        data=json.loads(Path(result['manifest']).read_text())
        self.assertEqual(data['duration_seconds'],.5)
        self.assertEqual(data['frames'],12)
        self.assertEqual(data['encoder_backend'],'libx264')
        self.assertEqual(result['render_backend'],'cpu')
        self.assertEqual(result['compute_backend'],'cpu')
        self.assertGreater(result['render_fps'],0)
        self.assertEqual(result['input_pixel_format'],'rgb24')
        self.assertEqual(result['stage_timings']['static_frames_reused'],11)
        self.assertEqual(data['stage_timings'],result['stage_timings'])
        # Half a second is intentionally too short for a genuine traversal.
        self.assertEqual(data['schedule']['episode_count'],0)
        self.assertTrue(data['schedule']['notice'])
        self.assertEqual(progress[-1],100)
        cancelled=self.root/'render'/'cancelled.mp4'
        with self.assertRaises(RenderCancelled):
            render_video(self.root,self.cfg,cancelled,cancel=lambda:True)
        self.assertFalse(cancelled.exists())
        self.assertFalse(cancelled.with_suffix('.png').exists())

    def test_manifest_and_route(self):
        cfg=validate_settings({**self.cfg,'duration_seconds':20},self.root)
        r=Renderer(self.root,cfg)
        states=r.timeline.manifest_events()
        self.assertTrue(states)
        self.assertEqual(states,r.timeline.manifest_events())
        # Phase has continuously moving positions rather than jumps.
        t=r.timeline.representative_time()
        states=[r.timeline.state(t+i/60) for i in range(8)]
        self.assertTrue(all(s is not None for s in states))
        self.assertLess(max(abs(a[0]-b[0])+abs(a[1]-b[1]) for a,b in zip(states,states[1:])),.03)

    def _add_species(self,ident,kind,locomotion="ground"):
        src=self.root/'assets'/'prey'/'diagnostic'
        dst=self.root/'assets'/'prey'/ident
        shutil.copytree(src,dst)
        data=json.loads((dst/'meta.json').read_text())
        data.update(id=ident,label=ident,behavior_kind=kind,locomotion=locomotion,
                    body_width_px=40)
        (dst/'meta.json').write_text(json.dumps(data))

    def test_multi_validation_and_species(self):
        self._add_species('diagnostic_bird','bird')
        self._add_species('diagnostic_insect','insect','flight')
        cfg=validate_settings({**self.cfg,'prey_ids':['diagnostic','diagnostic_bird','diagnostic','diagnostic_insect'],
                               'prey_count':3,'activity':'lively','sound_enabled':True,'sound_volume':.5},self.root)
        self.assertEqual(cfg['prey_ids'],['diagnostic','diagnostic_bird','diagnostic_insect'])
        self.assertEqual(cfg['prey_id'],'diagnostic')
        self.assertEqual(cfg['prey_count'],3)
        self.assertTrue(cfg['sound_enabled'])
        r=Renderer(self.root,cfg)
        self.assertLess(r.sprites['diagnostic_insect'].size_fraction,r.sprites['diagnostic'].size_fraction)
        self.assertFalse(r.sprites['diagnostic_insect'].has_idle)
        for changes in ({'prey_count':6},{'prey_ids':[]},{'activity':'crazy'},
                        {'sound_enabled':'yes'},{'sound_volume':1.1}):
            with self.assertRaises(EngineError):
                validate_settings({**self.cfg,**changes},self.root)

    def test_multi_tracks_no_visible_overlap(self):
        self._add_species('diagnostic_bird','bird')
        self._add_species('diagnostic_insect','insect','flight')
        cfg=validate_settings({**self.cfg,'duration_seconds':30,'size_fraction':.14,
                               'prey_ids':['diagnostic','diagnostic_bird','diagnostic_insect'],
                               'prey_count':3,'activity':'lively'},self.root)
        r=Renderer(self.root,cfg)
        peak=0
        for j in range(30*cfg['fps']):
            boxes=[]
            for e,state in r.timeline.states(j/cfg['fps']):
                rect=r.sprites[e.prey_id].collision_rect(state)
                if _visible_rect(rect):
                    self.assertTrue(all(not _rect_overlap(rect,old) for old in boxes))
                    boxes.append(rect)
            peak=max(peak,len(boxes))
        self.assertGreaterEqual(peak,2)
        self.assertLessEqual(peak,3)
        events=r.timeline.manifest_events()
        self.assertEqual({e['prey_id'] for e in events},set(cfg['prey_ids']))
        for e in events:
            self.assertTrue('object_id' in e and 'x0' in e['states'][0])
            if e['behavior_kind']=='insect':
                self.assertEqual(e['locomotion'],'flight')
                self.assertTrue(all(m['motion']=='fly' for m in e['states']))
        # Frame-only prefix and full video plan render identically.
        t=r.timeline.representative_time()
        self.assertEqual(r.render(t).tobytes(),render_frame(self.root,cfg,t).tobytes())
        shorter=Renderer(self.root,cfg,plan_until=t+1/cfg['fps'])
        self.assertEqual(r.render(t).tobytes(),shorter.render(t).tobytes())
        self.assertEqual(events,Renderer(self.root,cfg).timeline.manifest_events())

    def test_sound_mux(self):
        try: find_ffmpeg(self.root)
        except EngineError: self.skipTest('FFmpeg unavailable')
        cfg={**self.cfg,'sound_enabled':True,'sound_volume':.3}
        out=self.root/'render'/'with_audio.mp4'
        data=render_video(self.root,cfg,out)
        manifest=json.loads(Path(data['manifest']).read_text())
        self.assertTrue(manifest['audio']['enabled'])
        self.assertIn('provenance',manifest['audio'])
        ffprobe=shutil.which('ffprobe')
        if ffprobe:
            info=json.loads(subprocess.check_output([ffprobe,'-v','error','-show_streams','-of','json',str(out)]))
            video=next(x for x in info['streams'] if x['codec_type']=='video')
            audio=next(x for x in info['streams'] if x['codec_type']=='audio')
            self.assertEqual(int(video['nb_frames']),12)
            self.assertEqual(audio['codec_name'],'aac')
            self.assertAlmostEqual(float(audio['duration']),.5,places=2)

    def test_new_defaults_and_pause_validation(self):
        self._add_species('diagnostic_bird','bird')
        self._add_species('diagnostic_insect','insect','flight')
        cfg=validate_settings({},self.root)
        self.assertEqual(cfg['duration_seconds'],1200)
        self.assertEqual(cfg['prey_count'],2)
        self.assertTrue(cfg['sound_enabled'])
        self.assertEqual(cfg['prey_mode'],'mixed')
        self.assertEqual(cfg['compute_backend'],'auto')
        self.assertEqual(cfg['species_interval_seconds'],180)
        self.assertEqual((cfg['effective_intro_seconds'],cfg['effective_outro_seconds']),(1.,7.))
        self.assertEqual(len(set(cfg['prey_ids'])),2)
        self.assertEqual(cfg,validate_settings({},self.root))
        self.assertEqual(validate_settings({'prey_id':'diagnostic'},self.root)['prey_ids'],['diagnostic'])
        for changes in ({'prey_mode':'bad'},{'species_interval_seconds':59},
                        {'species_interval_seconds':901},{'intro_seconds':-1},{'outro_seconds':31}):
            with self.assertRaises(EngineError):
                validate_settings(changes,self.root)
        short=validate_settings({'duration_seconds':8},self.root)
        self.assertTrue(short['pauses_adjusted'])
        self.assertEqual(short['effective_intro_seconds']+short['effective_outro_seconds'],0)
        twenty=validate_settings({'duration_seconds':20},self.root)
        self.assertFalse(twenty['pauses_adjusted'])

    def _assert_invisible_endpoints(self,r):
        for e in r.timeline.episodes:
            sprite=r.sprites[e.prey_id]
            self.assertGreaterEqual(e.start,r.timeline.active_start)
            self.assertLessEqual(e.end,r.timeline.active_end+1e-8)
            self.assertFalse(_visible_rect(sprite.collision_rect(e.state_at(e.start,e.size,r.timeline.aspect))))
            self.assertFalse(_visible_rect(sprite.collision_rect(e.state_at(math.nextafter(e.end,-math.inf),e.size,r.timeline.aspect))))

    def test_exact_intro_outro_and_real_entries(self):
        cfg=validate_settings({**self.cfg,'duration_seconds':20,'intro_seconds':3,'outro_seconds':5,
                               'prey_count':2,'activity':'lively'},self.root)
        r=Renderer(self.root,cfg)
        self.assertTrue(r.timeline.episodes)
        self._assert_invisible_endpoints(r)
        background=r.background.tobytes()
        for t in (0,1,2.99,15,18,19.99):
            self.assertEqual(r.render(t).tobytes(),background)
        t=r.timeline.representative_time()
        self.assertTrue(3<=t<15)
        self.assertNotEqual(r.render(t).tobytes(),background)
        self.assertEqual(r.render(t).tobytes(),render_frame(self.root,cfg,t).tobytes())

    def test_sequential_complete_blocks(self):
        self._add_species('diagnostic_bird','bird')
        cfg=validate_settings({**self.cfg,'duration_seconds':1200,'intro_seconds':3,'outro_seconds':5,
                               'prey_ids':['diagnostic','diagnostic_bird'],'prey_count':2,
                               'prey_mode':'sequential','species_interval_seconds':180,'activity':'lively'},self.root)
        r=Renderer(self.root,cfg)
        self._assert_invisible_endpoints(r)
        blocks={}
        for e in r.timeline.episodes:
            block=int((e.start-r.timeline.active_start+1e-7)//180)
            blocks.setdefault(block,set()).add(e.prey_id)
            self.assertLessEqual(e.end,r.timeline.active_start+(block+1)*180+1e-7)
        self.assertEqual(set(blocks),set(range(7)))
        self.assertTrue(all(len(v)==1 for v in blocks.values()))
        self.assertTrue(all(blocks[i]!=blocks[i+1] for i in range(6)))
        self.assertEqual(r.timeline.manifest_events(),Renderer(self.root,cfg).timeline.manifest_events())

    def test_real_sprite_twenty_second_preview(self):
        root=Path(__file__).resolve().parent.parent
        catalog=available_assets(root)
        ids={v['id'] for v in catalog['prey']}
        scenes={v['id'] for v in catalog['scenes']}
        if not {'black_rat','pigeon'}<=ids or 'sand_01' not in scenes:
            self.skipTest('Installed production atlas absent.')
        cfg=validate_settings({'duration_seconds':20,'prey_ids':['black_rat','pigeon'],
            'prey_count':2,'seed':19,'scene_id':'sand_01','width':320,'height':180,'fps':30,
            'sound_enabled':False},root)
        r=Renderer(root,cfg)
        self.assertTrue(r.timeline.episodes)
        self._assert_invisible_endpoints(r)
        t=r.timeline.representative_time()
        self.assertTrue(1<t<13)
        self.assertAlmostEqual(r.sprites['pigeon'].size_fraction,cfg['size_fraction'],places=4)
        self.assertEqual(r.render(.99).tobytes(),r.background.tobytes())
        self.assertEqual(r.render(13).tobytes(),r.background.tobytes())
        self.assertNotEqual(r.render(t).tobytes(),r.background.tobytes())

    def test_backend_validation_and_cpu(self):
        cfg=validate_settings(self.cfg,self.root)
        with patch("cat_tv.engine.probe_nvenc",side_effect=AssertionError("CPU must not probe")):
            compositor,details=_prepare_backends(None,cfg,"unused")
        self.assertIsNone(compositor)
        self.assertEqual(details["render_backend"],"cpu")
        self.assertEqual(details["encoder_backend"],"libx264")
        for mode in ("auto","gpu","cpu"):
            self.assertEqual(validate_settings({**self.cfg,"compute_backend":mode},self.root)["compute_backend"],mode)
        with self.assertRaises(EngineError):
            validate_settings({**self.cfg,"compute_backend":"unknown"},self.root)

    def test_auto_independent_fallback_and_forced_gpu(self):
        class Unavailable:
            def __init__(self,renderer): raise RuntimeError("Mock unavailable hardware")
        fake=SimpleNamespace(GpuCompositor=Unavailable)
        cfg=validate_settings({**self.cfg,"compute_backend":"auto"},self.root)
        with patch.dict(sys.modules,{"cat_tv.gpu_compositor":fake}):
            with patch("cat_tv.engine.probe_nvenc",return_value=(True,"verified")):
                comp,result=_prepare_backends(None,cfg,"unused")
                self.assertIsNone(comp)
                self.assertEqual(result["render_backend"],"cpu")
                self.assertEqual(result["encoder_backend"],"h264_nvenc")
                self.assertTrue(any("composition unavailable" in x for x in result["backend_notes"]))
                with self.assertRaises(EngineError):
                    _prepare_backends(None,dict(cfg,compute_backend="gpu"),"unused")
            with patch("cat_tv.engine.probe_nvenc",return_value=(False,"Mock encoder failure")):
                comp,result=_prepare_backends(None,cfg,"unused")
                self.assertEqual(result["encoder_backend"],"libx264")
                with self.assertRaises(EngineError):
                    _prepare_backends(None,dict(cfg,compute_backend="gpu"),"unused")

    def test_gpu_nv12_path_selection_and_fallback(self):
        class Fake:
            info={"renderer":"mock discrete GPU"}
            def __init__(self,renderer): self.renderer=renderer
            def render(self,t): return Image.new("RGB",(self.renderer.width,self.renderer.height))
            def render_nv12(self,t): return bytes(self.renderer.width*self.renderer.height*3//2)
            def close(self): pass
        cfg=validate_settings({**self.cfg,"compute_backend":"gpu"},self.root)
        renderer=Renderer(self.root,cfg)
        fake=SimpleNamespace(GpuCompositor=Fake)
        with patch.dict(sys.modules,{"cat_tv.gpu_compositor":fake}),patch("cat_tv.engine.probe_nvenc",return_value=(True,"verified")),patch("cat_tv.engine._probe_nv12_stream"):
            comp,result=_prepare_backends(renderer,cfg,"unused")
            self.assertEqual(result["input_pixel_format"],"nv12")
            self.assertEqual(result["encoder_backend"],"h264_nvenc")
            with patch.object(Fake,"render_nv12",return_value=b"wrong"):
                comp,result=_prepare_backends(renderer,cfg,"unused")
                self.assertEqual(result["input_pixel_format"],"rgb24")
                self.assertTrue(any("NV12 unavailable" in x for x in result["backend_notes"]))
            with patch("cat_tv.engine.probe_nvenc",return_value=(False,"encoder unavailable")):
                comp,result=_prepare_backends(renderer,dict(cfg,compute_backend="auto"),"unused")
                self.assertEqual(result["input_pixel_format"],"rgb24")
                self.assertEqual(result["encoder_backend"],"libx264")

    def test_nvenc_probe_cache(self):
        fake_exe=self.root/"mockffmpeg.exe"
        fake_exe.write_bytes(b"placeholder")
        _NVENC_CACHE.clear()
        try:
            with patch("cat_tv.engine._gpu_fingerprint",return_value=("test","fake GPU")),                  patch("cat_tv.engine.subprocess.run",return_value=SimpleNamespace(returncode=0,stderr="")) as run:
                self.assertTrue(probe_nvenc(str(fake_exe))[0])
                self.assertTrue(probe_nvenc(str(fake_exe))[0])
                self.assertEqual(run.call_count,1)
                args=run.call_args.args[0]
                self.assertIn("h264_nvenc",args)
                self.assertIn("null",args)
                self.assertEqual(args[args.index("-frames:v")+1],"3")
        finally:
            _NVENC_CACHE.clear()

    def test_midrender_failure_does_not_fallback(self):
        try: find_ffmpeg(self.root)
        except EngineError: self.skipTest("FFmpeg unavailable")
        class Failing:
            def __init__(self): self.count=0;self.closed=False
            def render(self,t):
                self.count+=1
                if self.count>1: raise RuntimeError("GPU lost")
                return Image.new("RGB",(320,180))
            def close(self): self.closed=True
        comp=Failing()
        backend={"compute_backend":"auto","render_backend":"gpu","encoder_backend":"libx264","backend_notes":[],"gpu_info":{}}
        out=self.root/"render"/"gpu_failed.mp4"
        with patch("cat_tv.engine._prepare_backends",return_value=(comp,backend)):
            with self.assertRaisesRegex(EngineError,"no backend was switched"):
                render_video(self.root,dict(self.cfg,compute_backend="auto",duration_seconds=20),out)
        self.assertTrue(comp.closed)
        self.assertFalse(out.exists())
        self.assertFalse(out.with_suffix(".manifest.json").exists())

if __name__=='__main__':
    unittest.main()
