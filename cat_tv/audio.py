"""Real licensed animal recordings, mixed deterministically with visual states.

The audio bank contains actual animal recordings, not synthetic animal voices.
No sample for a species/state means silence. Samples are gently faded, panned
and gain-limited. No ultrasonic or distress-call effects are generated.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import heapq
import itertools
import math
import os
from pathlib import Path
import wave

import numpy as np

SAMPLE_RATE = 44100
BLOCK_FRAMES = SAMPLE_RATE
VOICE_CACHE_LIMIT = 16
AUDIO_PROVENANCE = {
    "kind": "licensed_animal_recordings",
    "source": "assets/audio/manifest.json",
    "recorded": True,
    "description": "Actual licensed animal recordings; excerpts, gain, fades and stereo panning; no synthesized voices or music.",
}
PEAK_LIMIT = 0.16  # digital peak ceiling, not an acoustic SPL guarantee


class AudioCancelled(RuntimeError):
    """Audio generation was cancelled; no partial output is retained."""


@dataclass(frozen=True)
class State:
    start: float
    end: float
    x0: float
    y0: float
    x1: float
    y1: float
    clip: str
    kind: str
    prey: str
    object_id: str

    def position(self, t: float) -> tuple[float, float]:
        # Visual paths may be curved; approximate panning from known endpoints.
        u = max(0.0, min(1.0, (t - self.start) / max(1e-6, self.end - self.start)))
        return self.x0 + (self.x1 - self.x0) * u, self.y0 + (self.y1 - self.y0) * u


@dataclass
class Cue:
    start: int
    data: np.ndarray

    @property
    def end(self) -> int:
        return self.start + len(self.data)


def _finite(value, fallback: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return fallback
    return result if math.isfinite(result) else fallback


def _state_list(events, duration: float, settings: dict) -> list[State]:
    states = []
    fallback_prey = str(settings.get("prey_id", "rodent"))
    for n, ep in enumerate(events or []):
        if not isinstance(ep, dict):
            continue
        route = ep.get("route") or [[.5, .5], [.5, .5]]
        default = (route[0] if route and isinstance(route[0], (tuple, list)) and len(route[0]) == 2 else [.5, .5])
        default1 = (route[-1] if route and isinstance(route[-1], (tuple, list)) and len(route[-1]) == 2 else default)
        for e in ep.get("states", []):
            if not isinstance(e, dict):
                continue
            start = _finite(e.get("start"), 0.0)
            end = _finite(e.get("end"), start)
            if end <= 0.0 or start >= duration or end <= start:
                continue
            prey = str(ep.get("prey_id", fallback_prey))
            kind = str(ep.get("behavior_kind") or "rodent").lower()
            states.append(State(
                start, end,
                _finite(e.get("x0"), _finite(default[0], .5)),
                _finite(e.get("y0"), _finite(default[1], .5)),
                _finite(e.get("x1"), _finite(default1[0], .5)),
                _finite(e.get("y1"), _finite(default1[1], .5)),
                str(e.get("clip", "idle")).lower(), kind,
                prey, str(ep.get("object_id", n)),
            ))
    return sorted(states, key=lambda s: (s.start, s.object_id, s.prey, s.clip))


def _seed(base: int, state: State) -> int:
    # Never use Python hash(): its process-local salt defeats reproducibility.
    data = f"{base}|{state.object_id}|{state.prey}|{state.start:.6f}|{state.clip}".encode()
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "little")


def _bank_manifest(root):
    if root is None:
        return []
    path=Path(root)/"assets"/"audio"/"manifest.json"
    if not path.is_file():
        return []
    data=json.loads(path.read_text(encoding="utf8"))
    if data.get("schema_version")!=1 or not isinstance(data.get("sources"),list):
        raise ValueError("Invalid recorded audio manifest.")
    return data["sources"]


def audio_provenance(root,settings):
    selected=set(settings.get("prey_ids") or [settings.get("prey_id")])
    sources=[{k:v for k,v in item.items() if k not in ("download_url",)}
             for item in _bank_manifest(root) if item.get("prey_id") in selected and item.get("enabled",True)]
    return dict(AUDIO_PROVENANCE,sources=sources)


class SoundBank:
    def __init__(self,root,enabled=True,prey_ids=None):
        self.samples={}
        self._voice_cache=OrderedDict()
        if not enabled or root is None:
            return
        base=(Path(root)/"assets"/"audio").resolve()
        for record in _bank_manifest(root):
            if not record.get("enabled",True) or (prey_ids is not None and record["prey_id"] not in prey_ids):
                continue
            path=(base/record["file"]).resolve()
            if not path.is_relative_to(base) or not path.is_file():
                raise ValueError("Missing or invalid animal sound: "+record["id"])
            with wave.open(str(path),"rb") as reader:
                if (reader.getnchannels(),reader.getsampwidth(),reader.getframerate())!=(1,2,SAMPLE_RATE):
                    raise ValueError("Animal recording must be mono PCM16, 44100 Hz.")
                y=np.frombuffer(reader.readframes(reader.getnframes()),dtype="<i2").astype(np.float32)/32768.
            ranges=[]
            for left,right in record["ranges"]:
                start=max(0,round(float(left)*SAMPLE_RATE));end=min(len(y),round(float(right)*SAMPLE_RATE))
                if end-start>=300:
                    ranges.append((start,end))
            if not ranges:
                raise ValueError("No approved excerpts: "+record["id"])
            self.samples.setdefault((record["prey_id"],record["slot"]),[]).append((y,ranges))

    def has(self,prey,slot):
        return bool(self.samples.get((prey,slot)))

    def excerpt(self,prey,slot,length,rng):
        entries=self.samples.get((prey,slot),[])
        if not entries:
            return None
        entry=int(rng.integers(len(entries)))
        y,ranges=entries[entry]
        cache_key=None
        # Preserve complete curated calls, rather than cutting random
        # syllables from a vocal recording or synthesizing a substitute.
        if slot in ("squeak","coo"):
            a,b=ranges[int(rng.integers(len(ranges)))]
            n=min(b-a,max(4,round(length*SAMPLE_RATE)))
            cache_key=(prey,slot,entry,a,n)
            if cache_key in self._voice_cache:
                best,peak=self._voice_cache[cache_key]
                self._voice_cache.move_to_end(cache_key)
                return self._gain(best,peak,slot,rng)
            best=y[a:a+n].copy()
            best-=np.mean(best,dtype=np.float64)
        else:
            best=None;best_rms=-1.
            for _ in range(4):
                a,b=ranges[int(rng.integers(len(ranges)))]
                n=min(b-a,max(4,round(length*SAMPLE_RATE)))
                i=a+int(rng.integers(max(1,b-a-n+1)))
                chunk=y[i:i+n].copy()
                chunk-=np.mean(chunk,dtype=np.float64)
                rms=float(np.sqrt(np.mean(chunk*chunk)))
                if rms>best_rms:
                    best,best_rms=chunk,rms
            if best is None or best_rms<.00025:
                return None
        # Remove low-frequency recording rumble and harsh step clicks without
        # changing the pitch or replacing the actual recorded sounds.
        f=np.fft.rfftfreq(len(best),1/SAMPLE_RATE)
        cutoff={"squeak":500.,"coo":85.,"steps":100.,"buzz":70.}[slot]
        high=f/np.maximum(1.,np.sqrt(f*f+cutoff*cutoff))
        low=1./np.sqrt(1.+(f/4000.)**8) if slot=="steps" else 1.
        best=np.fft.irfft(np.fft.rfft(best)*high*low,n=len(best)).astype(np.float32)
        peak=float(np.max(np.abs(best)))
        if cache_key is not None:
            self._voice_cache[cache_key]=(best,peak)
            if len(self._voice_cache)>VOICE_CACHE_LIMIT:
                self._voice_cache.popitem(last=False)
        return self._gain(best,peak,slot,rng)

    @staticmethod
    def _gain(best,peak,slot,rng):
        # Individual gains: coo is foreground, steps and bee background.
        target={"squeak":.21,"coo":.46,"steps":.075,"buzz":.055}[slot]
        if peak<1e-6:
            return None
        gain=min(12.,target/peak)*rng.uniform(.88,1.)
        return (best*gain).astype(np.float32)


def _pan_and_fade(sample,state,t,slot):
    n=len(sample)
    ts=t+np.arange(n,dtype=np.float64)/SAMPLE_RATE
    frac=np.clip((ts-state.start)/max(.00001,state.end-state.start),0.,1.)
    x=state.x0+(state.x1-state.x0)*frac
    y=state.y0+(state.y1-state.y0)*frac
    edge=np.minimum.reduce([x,y,1.-x,1.-y])
    gain=np.clip((edge+.025)/.105,0.,1.)
    f=min(n//2,max(1,round(SAMPLE_RATE*(.1 if slot=="buzz" else .025))))
    env=np.ones(n,np.float32)
    if f:
        ramp=np.sin(np.linspace(0,np.pi/2,f,dtype=np.float32))**2
        env[:f]=ramp;env[-f:]=ramp[::-1]
    sample=sample*gain.astype(np.float32)*env
    angle=((np.clip(x,0,1)-.5)*1.45+1)*math.pi/4.
    return np.column_stack((sample*np.cos(angle),sample*np.sin(angle))).astype(np.float32)


def _slot_cues(state,seed,duration,bank,slot,next_voice):
    if not bank.has(state.prey,slot):
        return
    rng=np.random.default_rng(_seed(seed,state) ^ int.from_bytes(hashlib.blake2b(slot.encode(),digest_size=8).digest(),"little"))
    key=(state.prey,slot)  # species-level cooldown; multiple animals never chatter continuously
    voice=slot in ("squeak","coo")
    t=max(0.,state.start)+float(rng.uniform(.035,.14))
    if voice:
        t=max(t,next_voice.get(key,0.))
    end=min(duration,state.end)
    while t<end:
        if voice and t<next_voice.get(key,0.):
            t=next_voice[key]
            if t>=end: break
        remaining=end-t
        # A recognizable call needs enough time to finish in one visual state.
        if remaining < ({"squeak":.16,"coo":.82}.get(slot,.025)):
            break
        x,y=state.position(t)
        if voice and min(x,y,1-x,1-y)<.05:
            t+=.16
            continue
        if slot=="squeak":
            length=.34;gap=float(rng.uniform(6.0,10.0))
        elif slot=="coo":
            length=1.18;gap=float(rng.uniform(3.2,5.8))
        elif slot=="steps":
            length=float(rng.uniform(.38,.78));gap=float(rng.uniform(.10,.35))
        else:
            length=float(rng.uniform(1.5,2.7));gap=-.10
        sample=bank.excerpt(state.prey,slot,min(length,remaining),rng)
        if sample is None:
            t+=max(.12,length+gap);continue
        stereo=_pan_and_fade(sample,state,t,slot)
        actual=len(sample)/SAMPLE_RATE
        if np.any(stereo):
            if voice:
                next_voice[key]=t+actual+gap
            yield Cue(round(t*SAMPLE_RATE),stereo)
        t+=max(.025,actual+gap)


def _cues(state: State,seed: int,duration: float,bank:SoundBank,next_voice):
    idle=state.clip in ("idle","rest","perch","wait","hover","peck")
    if state.prey=="black_rat":
        # User requested only intermittent real squeaks, no rat footsteps.
        slots=["squeak"]
    elif state.prey=="pigeon":
        if state.clip=="fly":
            return
        slots=["coo"] if idle else ["coo","steps"]
    elif state.prey=="honey_bee":
        if idle and state.clip!="hover":
            return
        slots=["buzz"]
    else:
        return
    yield from heapq.merge(*(_slot_cues(state,seed,duration,bank,slot,next_voice) for slot in slots),
                         key=lambda cue:cue.start)




def render_audio(root, settings, timeline_events, output: Path, cancel=None) -> Path:
    """Write exact-duration stereo 44100Hz signed 16-bit WAV of real recordings.

    Timeline events are a sequence of episode dictionaries with object_id,
    prey_id, behavior_kind, route and states (start/end/clip/x0/y0/x1/y1).
    Generation only retains one second of mixed PCM plus currently active
    short recorded excerpts and the caller's timeline. Disabled means exact silence.
    No hidden network downloads or global RNG. The final file is replaced only
    after successful completion, and scratch is removed on cancellation.
    """
    output = Path(output)
    duration = _finite(settings.get("duration_seconds"), 0.0)
    if duration <= 0:
        raise ValueError("Audio duration must be positive.")
    total = max(1, int(round(duration * SAMPLE_RATE)))
    enabled = bool(settings.get("sound_enabled", False))
    volume = max(0.0, min(1.0, _finite(settings.get("sound_volume"), .3)))
    seed = int(settings.get("seed", 0))
    states = _state_list(timeline_events, duration, settings) if enabled and volume else []
    bank = SoundBank(root,enabled and volume>0,{state.prey for state in states})
    next_voice = {}
    state_iter = iter(states)
    next_state = next(state_iter, None)
    seq = itertools.count()
    cue_heap = []
    active = []
    # Reuse one second of zero PCM for silent spans, including disabled audio.
    silent = bytes(BLOCK_FRAMES * 4)
    fade_frames = min(int(.03 * SAMPLE_RATE), total // 2)

    def advance(iterator):
        cue = next(iterator, None)
        if cue is not None:
            heapq.heappush(cue_heap, (cue.start, next(seq), cue, iterator))

    target = output.with_name(output.stem + ".part.wav")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with wave.open(str(target), "wb") as writer:
            writer.setnchannels(2)
            writer.setsampwidth(2)
            writer.setframerate(SAMPLE_RATE)
            writer.setnframes(total)
            for start in range(0, total, BLOCK_FRAMES):
                if cancel is not None and cancel():
                    raise AudioCancelled("Audio rendering cancelled")
                end = min(start + BLOCK_FRAMES, total)
                end_time = end / SAMPLE_RATE
                while next_state is not None and next_state.start < end_time:
                    advance(iter(_cues(next_state, seed, duration, bank,next_voice)))
                    next_state = next(state_iter, None)
                while cue_heap and cue_heap[0][0] < end:
                    _, _, cue, iterator = heapq.heappop(cue_heap)
                    if cue.end > start:
                        active.append(cue)
                    advance(iterator)
                if not active:
                    writer.writeframesraw(silent[:(end - start) * 4])
                    continue
                mix = np.zeros((end - start, 2), dtype=np.float32)
                remaining = []
                for cue in active:
                    a = max(start, cue.start)
                    b = min(end, cue.end)
                    if b > a:
                        mix[a - start:b - start] += cue.data[a - cue.start:b - cue.start]
                    if cue.end > end:
                        remaining.append(cue)
                active = remaining
                # Digital peak ceiling; physical playback level is uncontrolled.
                mix *= volume
                mix /= PEAK_LIMIT
                np.tanh(mix,out=mix)
                mix *= PEAK_LIMIT
                # Interior blocks have unity fade, so allocate no per-sample
                # index/envelope there. Edge blocks use the original formula.
                if fade_frames and (start<fade_frames or end>total-fade_frames):
                    ix = np.arange(start, end)
                    fade = np.minimum(1.0, np.minimum(ix / fade_frames, (total - 1 - ix) / fade_frames))
                    mix *= fade[:, None]
                mix *= 32767.0
                np.rint(mix,out=mix)
                pcm = mix.astype("<i2")
                writer.writeframesraw(pcm.tobytes())
        if cancel is not None and cancel():
            raise AudioCancelled("Audio rendering cancelled")
        os.replace(target, output)
        return output
    except BaseException:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise


__all__ = ["AUDIO_PROVENANCE", "AudioCancelled", "SAMPLE_RATE", "PEAK_LIMIT", "render_audio", "audio_provenance"]
