"""Optional hardware GPU integration; no software renderer may pass this test."""
import unittest
from pathlib import Path

import numpy as np
from cat_tv.engine import Renderer, validate_settings
from cat_tv.gpu_compositor import GpuCompositor, GPUUnavailable, probe_gpu


class GPUHardwareTest(unittest.TestCase):
    def test_hardware_active_and_empty(self):
        try:
            info = probe_gpu()
        except GPUUnavailable as exc:
            self.skipTest(str(exc))
        root = Path(__file__).resolve().parents[1]
        if not (root/"assets/prey/black_rat/meta.json").is_file():
            self.skipTest("Real approved rat asset not installed.")
        cfg = validate_settings({
            "width":638, "height":358, "fps":30, "duration_seconds":20,
            "seed":77, "prey_ids":["black_rat"], "scene_id":"ground_grey",
            "intro_seconds":2, "outro_seconds":2, "prey_count":1,
            "activity":"lively", "sound_enabled":False,
        },root)
        renderer = Renderer(root,cfg)
        gpu = GpuCompositor(renderer)
        try:
            self.assertEqual(gpu.info["renderer"],info["renderer"])
            blank = gpu.render(0.)
            self.assertEqual(blank.mode,"RGB")
            self.assertEqual(blank.size,(638,358))
            np.testing.assert_array_equal(np.asarray(blank),np.asarray(renderer.render(0.)))
            t = renderer.timeline.representative_time()
            self.assertTrue(renderer.timeline.states(t))
            cpu = np.array(renderer.render(t),dtype=np.int16)
            actual = np.array(gpu.render(t),dtype=np.int16)
            diff = np.abs(cpu-actual)
            self.assertLess(float(diff.mean()),1.5,
                            "GPU transforms and alpha compositing differ unexpectedly")
            self.assertGreater(int(np.count_nonzero(np.asarray(blank)!=actual)),100)
            np.testing.assert_array_equal(actual,np.asarray(gpu.render(t)))
            # Verify actual GPU Y/UV bytes, padded final packed word and
            # limited-range BT.709 conversion against independent CPU math.
            for tt in (0.,t):
                rgb=np.asarray(gpu.render(tt),dtype=np.float32)/255
                y=rgb@np.asarray([.2126,.7152,.0722],dtype=np.float32)
                yy=np.floor(16+219*y+.5).clip(16,235).astype(np.uint8)
                uv=np.stack(((rgb[:,:,2]-y)/1.8556,(rgb[:,:,0]-y)/1.5748),axis=-1)
                uv=uv.reshape(358//2,2,638//2,2,2).mean(axis=(1,3))
                uv=np.floor(128+224*uv+.5).clip(16,240).astype(np.uint8)
                expected=np.concatenate((yy.ravel(),uv.ravel()))
                data=gpu.render_nv12(tt)
                self.assertEqual(len(data),638*358*3//2)
                delta=np.abs(expected.astype(np.int16)-np.frombuffer(data,np.uint8).astype(np.int16))
                self.assertLessEqual(int(delta.max()),1)
                self.assertEqual(gpu.render_nv12(tt),data)
        finally:
            gpu.close()
            gpu.close()


if __name__=="__main__":
    unittest.main()
