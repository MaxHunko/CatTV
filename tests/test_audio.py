import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from cat_tv.audio import SAMPLE_RATE, PEAK_LIMIT, AudioCancelled, render_audio, audio_provenance, SoundBank


BANK_ROOT = Path(__file__).resolve().parents[1]

def episode(kind="rodent", prey="black_rat", object_id=0, start=0., end=1., clip="run",
            x0=.2, x1=.2, y0=.5, y1=.5):
    return {
        "object_id": object_id, "prey_id": prey, "behavior_kind": kind,
        "start": start, "end": end, "route": [[x0, y0], [x1, y1]],
        "states": [{"start": start, "end": end, "clip": clip,
                    "x0": x0, "y0": y0, "x1": x1, "y1": y1}],
    }


def read(path):
    with wave.open(str(path), "rb") as stream:
        params = stream.getparams()
        pcm = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").reshape(-1, 2)
    return params, pcm


class AudioTest(unittest.TestCase):
    def test_off_exact_silence_length(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "track.wav"
            settings = {"duration_seconds": 1.35, "seed": 7}
            render_audio(None, settings, [episode()], p)
            params, pcm = read(p)
            self.assertEqual(params.nchannels, 2)
            self.assertEqual(params.sampwidth, 2)
            self.assertEqual(params.framerate, SAMPLE_RATE)
            self.assertEqual(len(pcm), round(1.35 * SAMPLE_RATE))
            self.assertFalse(np.any(pcm))

    def test_reproducible_stereo_and_ceiling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {"duration_seconds": 2.2, "seed": 31, "sound_enabled": True, "sound_volume": .8}
            events = [episode(start=-.3, end=1.7, object_id=i) for i in range(5)]
            a = render_audio(BANK_ROOT, settings, events, root / "a.wav")
            b = render_audio(BANK_ROOT, settings, events, root / "b.wav")
            self.assertEqual(a.read_bytes(), b.read_bytes())
            _, pcm = read(a)
            self.assertGreater(np.max(np.abs(pcm.astype(float))), 0)
            self.assertLessEqual(np.max(np.abs(pcm.astype(float))), 32767 * PEAK_LIMIT + 1)
            self.assertGreater(np.sum(pcm[:, 0].astype(float)**2), np.sum(pcm[:, 1].astype(float)**2))
            self.assertTrue(np.all(pcm[-1000:] == 0))
            self.assertTrue(np.all(pcm[0] == 0))

    def test_different_species_and_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {"duration_seconds": 1.2, "seed": 42, "sound_enabled": True, "sound_volume": 1.}
            waveforms = []
            for kind, prey in [("bird", "pigeon"), ("rodent", "black_rat"), ("insect", "honey_bee")]:
                p = render_audio(BANK_ROOT, settings, [episode(kind, prey, end=1.15)], root / (kind + ".wav"))
                _, pcm = read(p)
                self.assertTrue(np.any(pcm), kind)
                waveforms.append(pcm)
            for i, a in enumerate(waveforms):
                for b in waveforms[:i]:
                    self.assertFalse(np.array_equal(a, b))
            p = render_audio(BANK_ROOT, dict(settings, sound_volume=.3), [episode(end=1.15)], root / "quiet.wav")
            _, quiet = read(p)
            self.assertLess(np.max(np.abs(quiet.astype(float))), np.max(np.abs(waveforms[1].astype(float))))

    def test_recordings_provenance_and_no_synthetic_fallback(self):
        provenance=audio_provenance(BANK_ROOT,{"prey_ids":["black_rat","pigeon","honey_bee"]})
        self.assertTrue(provenance["recorded"])
        self.assertEqual(len(provenance["sources"]),5)
        self.assertTrue(all(x.get("license") and x.get("source_url") and x.get("wav_sha256") for x in provenance["sources"]))
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/"unknown.wav"
            render_audio(BANK_ROOT,{"duration_seconds":1,"sound_enabled":True},[episode("fish","fish")],p)
            self.assertFalse(np.any(read(p)[1]))

    def test_bank_scoping_and_voice_cache_preserve_rng(self):
        full = SoundBank(BANK_ROOT)
        limited = SoundBank(BANK_ROOT, prey_ids={"pigeon"})
        self.assertFalse(limited.has("black_rat", "squeak"))
        self.assertFalse(limited.has("honey_bee", "buzz"))
        self.assertTrue(limited.has("pigeon", "coo"))
        # Identical seeds choose identical real excerpts on the cold and warm
        # paths; cached filtering must not consume any extra random values.
        rng_ref = np.random.default_rng(123)
        rng_cold = np.random.default_rng(123)
        rng_warm = np.random.default_rng(123)
        expected = full.excerpt("pigeon", "coo", 1.18, rng_ref)
        cold = limited.excerpt("pigeon", "coo", 1.18, rng_cold)
        warm = limited.excerpt("pigeon", "coo", 1.18, rng_warm)
        np.testing.assert_array_equal(expected, cold)
        np.testing.assert_array_equal(cold, warm)
        self.assertEqual(rng_ref.random(), rng_warm.random())

    def test_offscreen_cancellation_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            p = root / "out.wav"
            settings = {"duration_seconds": 2.5, "sound_enabled": True}
            render_audio(BANK_ROOT, settings, [episode(x0=-.8, x1=-.3)], p)
            _, pcm = read(p)
            self.assertFalse(np.any(pcm))
            old = p.read_bytes()
            calls = 0
            def cancel():
                nonlocal calls
                calls += 1
                return calls >= 2
            with self.assertRaises(AudioCancelled):
                render_audio(BANK_ROOT, settings, [episode(end=2.5)], p, cancel=cancel)
            self.assertEqual(p.read_bytes(), old)
            self.assertFalse((root / "out.part.wav").exists())


if __name__ == "__main__":
    unittest.main()
