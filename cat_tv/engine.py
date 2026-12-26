"""Deterministic 2.5-D Cat TV frames and streaming MP4 encoder.

Coordinates are normalized to frame width/height.  Sprite direction 0 faces
right; subsequent directions turn counterclockwise (NE, N, NW, ...).  Sprites
are authored RGBA animations, not generated geometric substitute animals.
"""
from __future__ import annotations

import bisect
import functools
import hashlib
import heapq
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageEnhance, ImageDraw, ImageFilter, ImageOps

SUPPORTED_FPS = (24, 25, 30, 50, 60)
DEFAULTS = {
    "width": 1280, "height": 720, "fps": 30, "duration_seconds": 1200,
    "seed": 1, "size_fraction": .16, "speed": 1., "density": 1.,
    "contrast": "natural", "prey_count": 2, "activity": "balanced",
    "sound_enabled": True, "sound_volume": .3,
    "prey_mode": "mixed", "species_interval_seconds": 180,
    "compute_backend": "auto",
    "intro_seconds": 1., "outro_seconds": 7.,
}
R = Image.Resampling


class EngineError(RuntimeError):
    """A user-readable engine failure."""


class RenderCancelled(EngineError):
    """Render was cancelled; incomplete output was discarded."""


def _read_json(path):
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise EngineError(f"Cannot read asset metadata: {path.name}: {e}") from e
    if not isinstance(data, dict):
        raise EngineError(f"Metadata must be an object: {path.name}")
    return data


def _relative(base, relative):
    if not isinstance(relative, str) or not relative:
        raise EngineError("Asset path must be a relative string.")
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or Path(relative).is_absolute():
        raise EngineError("Asset path escapes its directory.")
    if not path.is_file():
        raise EngineError(f"Asset file is missing: {relative}")
    return path


def _assets(root, kind):
    base = Path(root) / "assets" / kind
    if not base.is_dir():
        return {}
    name = "meta.json" if kind == "prey" else "scene.json"
    result = {}
    for item in sorted(base.iterdir()):
        if not item.is_dir() or not (item / name).is_file():
            continue
        data = _read_json(item / name)
        ident = data.get("id", item.name)
        if not isinstance(ident, str) or ident != item.name or ident in result:
            raise EngineError(f"Asset ID must match directory: {item.name}")
        # An explicitly unapproved asset is not offered in the UI.
        if data.get("approved") is False:
            continue
        result[ident] = (item, data)
    return result


BEHAVIOR_KINDS = ("rodent", "bird", "insect", "fish")
SPECIES_SCALE = {"rodent": 1., "bird": .84, "insect": .26, "fish": .82}
PREY_SCALE = {"pigeon": 1.0}  # Pigeon: +19% relative to the prior 0.84 factor.
PROFILE = {
    "rodent": {"base": .094, "burst": 2.25, "pause": (.45, 1.45), "rest": (1.1, 3.8), "wiggle": .055},
    "bird": {"base": .10, "burst": 1.9, "pause": (.75, 2.15), "rest": (1.5, 4.9), "wiggle": .12},
    "insect": {"base": .13, "burst": 1.65, "pause": (.22, .95), "rest": (.7, 2.5), "wiggle": .15},
    "fish": {"base": .075, "burst": 1.45, "pause": (.9, 2.2), "rest": (1.4, 4.2), "wiggle": .09},
}
ACTIVITY = {
    "calm": (.76, 1.4, 1.5, .22),
    "balanced": (1., 1., 1., .48),
    "lively": (1.25, .68, .6, .76),
}


def _behavior_kind(data):
    kind = data.get("behavior_kind", "rodent")
    return kind if kind in BEHAVIOR_KINDS else "rodent"


def available_assets(root: Path) -> dict:
    return {
        kind: [{"id": ident, "label": data.get("label", ident),
                **({"behavior_kind": _behavior_kind(data)} if kind=="prey" else {})}
               for ident, (_, data) in _assets(root, kind).items()]
        for kind in ("prey", "scenes")
    }


def _number(data, key, lo, hi, integer=False):
    v = data.get(key, DEFAULTS.get(key))
    if isinstance(v, bool):
        raise EngineError(f"{key}: expected a number.")
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        raise EngineError(f"{key}: expected a number.") from None
    if not math.isfinite(n) or n < lo or n > hi:
        raise EngineError(f"{key}: expected a value in {lo}–{hi}.")
    if integer and n != int(n):
        raise EngineError(f"{key}: expected an integer.")
    return int(n) if integer else n


def validate_settings(settings, root) -> dict:
    if not isinstance(settings, dict):
        raise EngineError("Settings must be an object.")
    values = dict(DEFAULTS)
    values.update(settings)
    out = {
        "width": _number(values, "width", 320, 3840, True),
        "height": _number(values, "height", 180, 2160, True),
        "fps": _number(values, "fps", min(SUPPORTED_FPS), max(SUPPORTED_FPS), True),
        "duration_seconds": _number(values, "duration_seconds", .1, 14400),
        "size_fraction": _number(values, "size_fraction", .035, .35),
        "prey_count": _number(values, "prey_count", 1, 5, True),
        "species_interval_seconds": _number(values, "species_interval_seconds", 60, 900, True),
        "intro_seconds": _number(values, "intro_seconds", 0., 30.),
        "outro_seconds": _number(values, "outro_seconds", 0., 30.),
        "sound_volume": _number(values, "sound_volume", 0., 1.),
        "speed": _number(values, "speed", .25, 3.),
        "density": _number(values, "density", .25, 3.),
    }
    # Do not pass a 63-bit integer through float: keep its exact seed.
    seed = values["seed"]
    if isinstance(seed, bool):
        raise EngineError("seed: expected an integer.")
    try:
        s = str(seed)
        if "." in s or "e" in s.lower():
            raise ValueError
        n = int(s)
    except (ValueError, TypeError):
        raise EngineError("seed: expected an integer.") from None
    if not 0 <= n < 2**63:
        raise EngineError("seed: expected an integer from 0 to 9223372036854775807.")
    out["seed"] = n
    if out["width"] % 2 or out["height"] % 2:
        raise EngineError("Width and height must be even (H.264 compatibility).")
    if out["fps"] not in SUPPORTED_FPS:
        raise EngineError("fps: choose 24, 25, 30, 50 or 60.")
    if values["contrast"] not in ("natural", "high"):
        raise EngineError("Contrast must be natural or high.")
    out["contrast"] = values["contrast"]
    if not isinstance(values["activity"],str) or values["activity"] not in ACTIVITY:
        raise EngineError("activity: choose calm, balanced or lively.")
    out["activity"] = values["activity"]
    if values["prey_mode"] not in ("mixed","sequential"):
        raise EngineError("prey_mode: choose mixed or sequential.")
    out["prey_mode"] = values["prey_mode"]
    if values["compute_backend"] not in ("auto","gpu","cpu"):
        raise EngineError("compute_backend: choose auto, gpu or cpu.")
    out["compute_backend"] = values["compute_backend"]
    # Preview pauses are proportionally shortened only if necessary to leave
    # up to twelve seconds for one complete natural entry and exit. The full
    # twenty-minute default preserves the requested three/five second rests.
    encoded_duration=max(1,round(out["duration_seconds"]*out["fps"]))/out["fps"]
    total_pause=out["intro_seconds"]+out["outro_seconds"]
    available=max(0.,encoded_duration-min(12.,encoded_duration))
    factor=min(1.,available/total_pause) if total_pause else 1.
    out["effective_intro_seconds"]=out["intro_seconds"]*factor
    out["effective_outro_seconds"]=out["outro_seconds"]*factor
    out["pauses_adjusted"]=factor<1.-1e-9
    if not isinstance(values["sound_enabled"], bool):
        raise EngineError("sound_enabled: expected true or false.")
    out["sound_enabled"] = values["sound_enabled"]
    catalog = _assets(root, "prey")
    if not catalog:
        raise EngineError("No available prey assets; install approved asset files.")
    selected = values.get("prey_ids")
    if selected is None:
        legacy=values.get("prey_id")
        if legacy:
            selected=[legacy]
        else:
            # Seeded selection of two distinct approved prey, no accidental
            # dependence on directory order or Python's salted hash.
            selected=random.Random(n ^ 0xC47F1E1D).sample(sorted(catalog),min(2,len(catalog)))
    if not isinstance(selected, (list, tuple)) or not selected:
        raise EngineError("prey_ids: choose at least one prey asset.")
    if len(selected)>100:
        raise EngineError("Too many prey IDs.")
    unique=[]
    for ident in selected:
        if not isinstance(ident, str) or ident not in catalog:
            raise EngineError(f"Unknown prey asset: {ident!r}.")
        if ident not in unique:
            unique.append(ident)
    out["prey_ids"]=unique
    out["prey_id"]=unique[0]  # legacy clients
    scenes = _assets(root,"scenes")
    if not scenes:
        raise EngineError("No available scenes.")
    ident = values.get("scene_id") or next(iter(scenes))
    if not isinstance(ident,str) or ident not in scenes:
        raise EngineError(f"Unknown scene asset: {ident!r}.")
    out["scene_id"]=ident
    return out


def _ease(u):
    # Brief smooth acceleration/deceleration, mostly natural steady travel.
    ramp = .14
    if u < ramp:
        return (u*u / (2*ramp)) / (1-ramp)
    if u > 1-ramp:
        return 1 - (((1-u)**2 / (2*ramp)) / (1-ramp))
    return (u - ramp/2) / (1-ramp)


class Route:
    """Smooth Catmull-Rom curve, resampled in normalized frame coordinates."""
    def __init__(self, points, aspect):
        if len(points) < 2:
            raise EngineError("Route requires at least two points.")
        self.points = points
        self.coords = []
        self.ds = [0.]
        for i in range(len(points) - 1):
            p0, p1, p2, p3 = (points[max(0, i - 1)], points[i],
                              points[i + 1], points[min(len(points) - 1, i + 2)])
            for j in range(40):
                t = j / 40
                xy = tuple(.5 * ((2*p1[k]) + (-p0[k]+p2[k])*t
                    + (2*p0[k]-5*p1[k]+4*p2[k]-p3[k])*t*t
                    + (-p0[k]+3*p1[k]-3*p2[k]+p3[k])*t*t*t) for k in range(2))
                self.coords.append(xy)
        self.coords.append(points[-1])
        for a,b in zip(self.coords, self.coords[1:]):
            self.ds.append(self.ds[-1] + math.hypot(b[0]-a[0], (b[1]-a[1])/aspect))
        self.length = self.ds[-1]
        if self.length < .01:
            raise EngineError("Route is too short.")

    def get(self, distance):
        distance = max(0., min(self.length, distance))
        i = min(len(self.coords)-2, max(0, bisect.bisect_right(self.ds, distance)-1))
        a,b = self.coords[i:i+2]
        span = self.ds[i+1]-self.ds[i]
        f = (distance-self.ds[i])/span if span > 1e-8 else 0.
        return (a[0]+(b[0]-a[0])*f, a[1]+(b[1]-a[1])*f)


@dataclass
class Move:
    start: float
    end: float
    distance0: float
    distance1: float
    clip: str
    phase0: float = 0.


@dataclass
class Episode:
    start: float
    end: float
    route: Route
    moves: list[Move]
    object_id: int = 0
    prey_id: str = ""
    behavior_kind: str = "rodent"
    size: float = .16
    peak_speed: float = .15
    locomotion: str = "ground"
    trace: Optional[dict] = None

    def state_at(self, t, size, aspect):
        if t < self.start or t >= self.end:
            return None
        for m in self.moves:
            if t < m.end:
                elapsed = max(0, t-m.start)
                u = min(1., elapsed / max(.001,m.end-m.start))
                distance = m.distance0+(m.distance1-m.distance0)*_ease(u)
                x,y = self.route.get(distance)
                ahead = self.route.get(min(self.route.length, distance+.008))
                behind = self.route.get(max(0., distance-.008))
                dx = ahead[0]-behind[0]
                dy = (ahead[1]-behind[1])/aspect
                angle = math.atan2(-dy, dx) % (2*math.pi)
                direction = int(math.floor(angle/(math.pi/4)+.5)) % 8
                stride = size * (.9 if m.clip == "run" else .56)
                phase = m.phase0 + (elapsed if self.locomotion=="flight" else (distance-m.distance0)/max(.0001,stride))
                return x,y,direction,m.clip,phase,elapsed,angle
        return None


def _route_points(data):
    routes = []
    for route in data.get("routes", []):
        if isinstance(route, dict):
            route = route.get("points", [])
        if not isinstance(route, list) or len(route)<2:
            raise EngineError("Scene route must contain at least two coordinate pairs.")
        points = []
        for point in route:
            if not isinstance(point, (list,tuple)) or len(point)!=2:
                raise EngineError("Invalid route point.")
            try:
                x,y = map(float,point)
            except (ValueError, TypeError):
                raise EngineError("Invalid route coordinate.") from None
            if not (math.isfinite(x) and math.isfinite(y) and -1<=x<=2 and -1<=y<=2):
                raise EngineError("Route coordinates outside supported bounds.")
            points.append((x,y))
        routes.append(points)
    return routes


def _default_route(rng, size, kind="rodent"):
    # Diversified crossings, including top/bottom entrances. Curves are
    # continuous and every direction comes from the corresponding real atlas.
    margin = max(.12, size*1.65)
    y = rng.uniform(.24,.76)
    wiggle=PROFILE[kind]["wiggle"]
    points = [(-margin,y),(.14, max(.12,min(.88,y+rng.uniform(-wiggle,wiggle)))),
              (.43,max(.12,min(.88,y+rng.uniform(-wiggle*2,wiggle*2)))),
              (.72,max(.12,min(.88,y+rng.uniform(-wiggle*2,wiggle*2)))),
              (1+margin,max(.12,min(.88,y+rng.uniform(-wiggle,wiggle))))]
    if rng.randrange(2):
        points=[(1-x,yy) for x,yy in points]
    if rng.randrange(3)==0:
        points=[(yy,x) for x,yy in points]
    return points


def _visible_rect(rect):
    return rect[0]<1 and rect[1]<1 and rect[2]>0 and rect[3]>0


def _rect_overlap(a,b):
    return a[0]<b[2] and a[2]>b[0] and a[1]<b[3] and a[3]>b[1]


def _rect_union(a,b):
    return (min(a[0],b[0]),min(a[1],b[1]),max(a[2],b[2]),max(a[3],b[3]))


def _pad_rect(a,px,py):
    return (a[0]-px,a[1]-py,a[2]+px,a[3]+py)


class Timeline:
    """Plan independently seeded prey tracks before rendering.

    Collision avoidance is intentionally conservative: swept alpha bounds of
    full sprites (tail included) reserve occupied areas. If too crowded, defer
    an entrance rather than hide an animal or create a teleport.
    """
    TRACE_STEP=.10

    def __init__(self, settings, scene, can_run=True, can_idle=True, margins=None, sprites=None, plan_until=None, cancel=None):
        self.settings=settings
        self.episodes=[]
        self.aspect=settings["width"]/settings["height"]
        self.scene=scene
        self.routes=_route_points(scene)
        self.sprites=sprites or {}
        self.track_count=settings.get("prey_count",2)
        ids=list(settings.get("prey_ids") or [settings.get("prey_id","")])
        random.Random(settings["seed"] ^ 0x8B21A37).shuffle(ids)
        rngs=[random.Random(settings["seed"] ^ ((i+1)*0x9E3779B97F4A7C15))
              for i in range(self.track_count)]
        self.by_agent=[[] for _ in rngs]
        self.starts_by_agent=[[] for _ in rngs]
        last_routes=[None]*len(rngs)
        recent=[]
        self.encoded_duration=max(1,round(settings["duration_seconds"]*settings["fps"]))/settings["fps"]
        self.active_start=settings.get("effective_intro_seconds",0.)
        self.active_end=self.encoded_duration-settings.get("effective_outro_seconds",0.)
        until=min(self.active_end,plan_until) if plan_until is not None else self.active_end
        sequence=settings.get("prey_mode","mixed")=="sequential"
        interval=settings.get("species_interval_seconds",180)
        pending=[(self.active_start+i*.43,i) for i in range(self.track_count)]
        heapq.heapify(pending)
        throttle=self.track_count>1
        def defer_to_block(block_end,obj):
            if sequence and block_end < self.active_end-1e-7:
                heapq.heappush(pending,(block_end+obj*.43,obj))
        # Plan only complete episodes. No pre-roll, no invisible late clipping,
        # and no new species entering until every previous episode has exited.
        # Prefix planning for static frames shares this original final horizon.
        while pending:
            if cancel and cancel():
                raise RenderCancelled("Rendering cancelled.")
            target,obj=heapq.heappop(pending)
            if target>=until-1e-8:
                break
            rng=rngs[obj]
            seq=len(self.by_agent[obj])
            if sequence:
                block=max(0,math.floor((target-self.active_start+1e-8)/interval))
                block_end=min(self.active_end,self.active_start+(block+1)*interval)
                ident=ids[block%len(ids)]
            else:
                block_end=self.active_end
                ident=ids[(obj+seq)%len(ids)]
            sprite=self.sprites.get(ident)
            kind=sprite.kind if sprite else "rodent"
            size=sprite.size_fraction if sprite else settings["size_fraction"]
            profile=PROFILE[kind]
            chosen=None
            can_fit=False
            # First episode may use a naturally separated lane, but must
            # still begin completely beyond the frame.
            initial=seq==0
            kept=[]
            for e in recent:
                if e.end>=target-.12:
                    kept.append(e)
                else:
                    e.trace=None
            recent=kept
            for attempt in range(8):
                if cancel and cancel():
                    raise RenderCancelled("Rendering cancelled.")
                # Near the end of the block/short clip, try a modest loop
                # entering/exiting the same edge. Shorter distance, not a
                # sped-up gait or forced exit.
                short=attempt>=4 and (block_end-target)<24.
                points,route_id=self._choose_route(rng,kind,size,sprite,margins,last_routes[obj],attempt,obj,initial,short)
                trial=self._make_episode(rng,target,initial,obj,ident,kind,size,points,
                                         sprite.has_run if sprite else can_run,
                                         sprite.has_idle if sprite else can_idle,
                                         sprite.locomotion if sprite else "ground",
                                         sprite.has_peck if sprite else False,
                                         short=short)
                if trial.end>block_end+1e-8:
                    continue
                # A conservative endpoint radius includes the entire alpha
                # silhouette (long tails too), not just the body center.
                can_fit=True
                if throttle:
                    self._trace(trial,sprite,self.active_end)
                    if any(self._collides(trial,e) for e in recent):
                        continue
                chosen=trial
                last_routes[obj]=route_id
                break
            if chosen is None:
                if not can_fit:
                    # Eight genuine candidate paths do not fit the remaining
                    # time. Stop this block cleanly instead of hard clipping.
                    defer_to_block(block_end,obj)
                    continue
                ends=[e.end for e in recent if e.end>target]
                delay=min(2.2,max(.55,(min(ends)-target)*.38)) if ends else .7
                retry=target+delay+rng.random()*.3
                if retry>=block_end:
                    defer_to_block(block_end,obj)
                else:
                    heapq.heappush(pending,(retry,obj))
                continue
            self.by_agent[obj].append(chosen)
            if throttle:
                recent.append(chosen)
            self.episodes.append(chosen)
            r0,r1=profile["rest"]
            rest=rng.uniform(r0,r1)*ACTIVITY[settings.get("activity","balanced")][2]/settings["density"]
            next_start=chosen.end+max(.25,rest)
            # Rest begins only after the complete silhouette has exited.
            if next_start>=block_end:
                defer_to_block(block_end,obj)
            else:
                heapq.heappush(pending,(next_start,obj))
        for agent in self.by_agent:
            agent.sort(key=lambda e:e.start)
        self.starts_by_agent=[[e.start for e in agent] for agent in self.by_agent]
        self.episodes.sort(key=lambda e:(e.start,e.object_id))
        self.starts=[e.start for e in self.episodes]
        for e in recent:
            e.trace=None

    def _choose_route(self,rng,kind,size,sprite,margins,last_route,attempt,obj=0,initial=False,short=False):
        pool=list(range(len(self.routes)))
        if last_route in pool and len(pool)>1:
            pool.remove(last_route)
        # Preserve authored scene routes but diversify starts and geometry for
        # multiple animals; alternate generative crossings on later retries.
        generated=not pool or (self.track_count>1 and (attempt>=3 or rng.random()<.23))
        # In crowded scenes try gently curved, separated strips sometimes.
        # This supplies simultaneous plausible crossings rather than relying
        # solely on intersections in the authored routes. Other episodes still
        # choose varying diagonal/vertical crossings with collision checking.
        lane=self.track_count>1 and ((initial and attempt==0) or (attempt in (2,4,6)))
        if short:
            route_id=None
            # Natural near-edge scouting loop: approach, curve around, then
            # withdraw through the same edge. Even at large size it enters
            # far enough to show the complete body before turning.
            margin_x=sprite.margins[0] if sprite else size*1.65
            depth=min(.43,max(.19,margin_x+.065))
            mid=(obj+.5)/self.track_count if self.track_count>1 else rng.uniform(.30,.70)
            mid=max(.24,min(.76,mid))
            spread=rng.uniform(.10,.18)
            points=[(-.12,mid-spread),(.06,mid-spread), (depth,mid-.04),
                    (depth*.90,mid+spread*.65),(.05,mid+spread),(-.12,mid+spread)]
            if rng.randrange(2): points=[(1-x,y) for x,y in points]
            # Occasionally a vertical entrance gives a shorter aspect-aware
            # route while preserving the full offscreen exit radius.
            if rng.randrange(3)==0:
                points=[(y,x) for x,y in points]
        elif lane:
            route_id=None
            mid=(obj+.5)/self.track_count
            width=max(.028,min(.095,.30/self.track_count))
            y=lambda: max(.055,min(.945,mid+rng.uniform(-width,width)))
            points=[(-.15,y()),(.12,y()),(.37,y()),(.64,y()),(.87,y()),(1.15,y())]
            if rng.randrange(2):
                points=[(1-x,yy) for x,yy in points]
        elif generated:
            points=_default_route(rng,size,kind)
            route_id=None
        else:
            route_id=rng.choice(pool)
            points=list(self.routes[route_id])
            if self.track_count>1 or kind!="rodent":
                wiggle=PROFILE[kind]["wiggle"]
                points=[points[0],*[(max(.06,min(.94,x+rng.uniform(-wiggle,wiggle))),
                                      max(.06,min(.94,y+rng.uniform(-wiggle,wiggle))))
                                    for x,y in points[1:-1]],points[-1]]
        mx,my=sprite.margins if sprite else (margins or (size*1.65,size*1.65*self.aspect))
        def extend(p):
            x,y=p
            if x<0: x=min(x,-mx)
            elif x>1: x=max(x,1+mx)
            if y<0: y=min(y,-my)
            elif y>1: y=max(y,1+my)
            if 0<=x<=1 and 0<=y<=1:
                edge=min((x,"left"),(1-x,"right"),(y,"top"),(1-y,"bottom"))[1]
                if edge=="left": x=-mx
                elif edge=="right": x=1+mx
                elif edge=="top": y=-my
                else: y=1+my
            return (x,y)
        # If a supplied route begins in the image, keep its original first
        # waypoint and prepend a real approach from outside.
        p0,p1=points[0],points[-1]
        a,b=extend(p0),extend(p1)
        points=[a,*([p0] if 0<=p0[0]<=1 and 0<=p0[1]<=1 else []),
                *points[1:-1],*([p1] if 0<=p1[0]<=1 and 0<=p1[1]<=1 else []),b]
        return points,route_id

    def _make_episode(self,rng,start,initial,obj,ident,kind,size,points,can_run,can_idle,locomotion="ground",can_peck=False,short=False):
        settings=self.settings
        prof=PROFILE[kind]
        activity,pause_mult,_,variety=ACTIVITY[settings.get("activity","balanced")]
        route=Route(points,self.aspect)
        length=route.length
        # Size-dependent stride with a visibility floor for tiny insects.
        scale=size/.10
        if kind=="insect": scale=max(.7,scale)
        base=prof["base"]*rng.uniform(.88,1.14)*settings["speed"]*scale*activity
        flight=locomotion=="flight"
        burst=base*prof["burst"]*rng.uniform(.85,1.13) if can_run or flight else base
        cuts=[0.,rng.uniform(.20,.36),rng.uniform(.48,.63),rng.uniform(.76,.89),1.]
        t=start
        moves=[]
        phase=0.
        peak=0.
        def add(a,b,clip,duration):
            nonlocal t,phase,peak
            d0,d1=a*length,b*length
            duration=max(.075,duration)
            moves.append(Move(t,t+duration,d0,d1,clip,phase))
            if flight:
                phase+=duration
            if clip not in ("idle","peck"):
                if not flight:
                    phase+=(d1-d0)/max(.0001,size*(.9 if clip=="run" else .56))
                peak=max(peak,(d1-d0)/duration/(1-.14))
            t+=duration
        def travel(a,b,fast=False):
            speed=burst if fast and (can_run or flight) else base*rng.uniform(.9,1.1)
            add(a,b,"run" if fast and can_run else "walk",(b-a)*length/speed)
        def pause(p,scale=1.):
            if can_idle or (can_peck and not flight):
                p0,p1=prof["pause"]
                clip="peck" if can_peck and not flight and (not can_idle or rng.random()<.65) else "idle"
                add(p,p,clip,rng.uniform(p0,p1)*pause_mult*scale*(.6 if short else 1.))
        travel(cuts[0],cuts[1])
        if rng.random()<.85: pause(cuts[1])
        travel(cuts[1],cuts[2],(can_run or flight) and rng.random()<.82)
        if not short and rng.random()<variety*.65: pause(cuts[2],.65)
        travel(cuts[2],cuts[3],(can_run or flight) and rng.random()<variety)
        if not short and can_idle and kind in ("bird","insect") and rng.random()<variety*.45:
            pause(cuts[3],.65)
        travel(cuts[3],1.,(can_run or flight) and rng.random()<variety*.65)
        return Episode(start,t,route,moves,obj,ident,kind,size,peak,locomotion)

    def _bounds(self,episode,t,sprite):
        state=episode.state_at(t,episode.size,self.aspect)
        if state is None:
            # Include exact endpoint for the sweep of the final partial tick.
            if t>=episode.end and t-episode.end<=self.TRACE_STEP+1e-7:
                state=episode.state_at(math.nextafter(episode.end,-math.inf),episode.size,self.aspect)
            elif t<episode.start and episode.start-t<=self.TRACE_STEP+1e-7:
                state=episode.state_at(episode.start,episode.size,self.aspect)
        if state is None:
            return None
        if sprite:
            return sprite.collision_rect(state)
        x,y,*_=state
        return (x-episode.size,y-episode.size*self.aspect*.5,
                x+episode.size,y+episode.size*self.aspect*.5)

    def _trace(self,episode,sprite,limit):
        dt=self.TRACE_STEP
        trace={}
        first=max(0,math.floor(episode.start/dt))
        last=math.ceil(episode.end/dt)  # plan full episodes, independent of requested output duration
        # Pad each swept interval for any acceleration, path curvature, and
        # in-between direction change. Most of the world is uncluttered.
        pad=.008+episode.peak_speed*dt*.55
        before=self._bounds(episode,first*dt,sprite)
        for i in range(first,last+1):
            after=self._bounds(episode,(i+1)*dt,sprite)
            if before is not None or after is not None:
                rect=before if after is None else after if before is None else _rect_union(before,after)
                rect=_pad_rect(rect,pad,pad*self.aspect)
                if _visible_rect(rect):
                    trace[i]=rect
            before=after
        episode.trace=trace

    @staticmethod
    def _collides(a,b):
        if a.end<=b.start or b.end<=a.start:
            return False
        a_trace,b_trace=a.trace or {},b.trace or {}
        if len(a_trace)>len(b_trace):
            a_trace,b_trace=b_trace,a_trace
        return any(i in b_trace and _rect_overlap(rect,b_trace[i]) for i,rect in a_trace.items())

    def states(self,t):
        active=[]
        for agent,starts in zip(self.by_agent,self.starts_by_agent):
            i=bisect.bisect_right(starts,t)-1
            if i>=0:
                e=agent[i]
                s=e.state_at(t,e.size,self.aspect)
                if s is not None:
                    active.append((e,s))
        return active

    def state(self,t):
        # Legacy inspection API: first active track, or None.
        states=self.states(t)
        return states[0][1] if states else None

    def representative_time(self):
        limit=self.settings["duration_seconds"]
        n=min(600,max(2,int(limit*10)+1))
        choices=[]
        for i in range(n):
            t=limit*i/n
            visible=[]
            for e,s in self.states(t):
                x,y,*_=s
                sprite=self.sprites.get(e.prey_id)
                rect=sprite.collision_rect(s) if sprite else (x-.04,y-.04,x+.04,y+.04)
                if min(rect[0],rect[1])>.012 and max(rect[2],rect[3])<.988:
                    visible.append((e.prey_id,x,y))
            if visible:
                mean=sum(abs(x-.5)+abs(y-.5)*.7 for _,x,y in visible)/len(visible)
                choices.append((-len({ident for ident,_,_ in visible}),-len(visible),mean,t))
        return min(choices)[3] if choices else min(.05,limit/2)

    def manifest_events(self):
        out=[]
        for e in self.episodes:
            states=[]
            for m in e.moves:
                source_info=self.sprites[e.prey_id].metadata.get("source_clips",{}).get(m.clip,{}) if e.prey_id in self.sprites else {}
                source_clip=source_info.get("name",m.clip) if isinstance(source_info,dict) else str(source_info) or m.clip
                x0,y0=e.route.get(m.distance0)
                x1,y1=e.route.get(m.distance1)
                states.append({"start":round(m.start,6),"end":round(m.end,6),
                               "distance0":round(m.distance0,6),"distance1":round(m.distance1,6),
                               "clip":m.clip,"source_clip":source_clip,"motion":("hover" if m.clip=="idle" else "fly") if e.locomotion=="flight" else ("swim" if e.locomotion=="swim" and m.clip not in ("idle","peck") else m.clip),
                               "x0":round(x0,6),"y0":round(y0,6),
                               "x1":round(x1,6),"y1":round(y1,6)})
            out.append({"object_id":e.object_id,"prey_id":e.prey_id,
                        "behavior_kind":e.behavior_kind,"locomotion":e.locomotion,"start":round(e.start,6),
                        "end":round(e.end,6),"size_fraction":e.size,
                        "route":e.route.points,"states":states})
        return out


@functools.lru_cache(maxsize=4096)
def _frame_bounds(path,mtime_ns):
    # mtime is part of the key so editing an atlas in the local studio does
    # not leave stale visual geometry in the collision planner.
    with Image.open(path) as img:
        return img.size,img.convert("RGBA").getchannel("A").getbbox()


class PreySprite:
    def __init__(self,ident,directory,metadata,settings):
        self.ident=ident
        self.directory=directory
        self.metadata=metadata
        self.settings=settings
        self.width=settings["width"]
        self.height=settings["height"]
        self.kind=_behavior_kind(metadata)
        locomotion=metadata.get("locomotion","swim" if self.kind=="fish" else "ground")
        self.locomotion=locomotion if locomotion in ("ground","flight","swim") else "ground"
        self.clips={}
        for clip in ("walk","run","idle","peck"):
            item=metadata.get("clips",{}).get(clip,{})
            if clip=="idle" and self.locomotion=="flight":
                # Flight-only assets may not stand on a hidden ground; accept
                # a pause only if authored metadata explicitly identifies hover.
                info=metadata.get("source_clips",{}).get("idle",{})
                source_name=info.get("name","") if isinstance(info,dict) else str(info)
                if "hover" not in source_name.lower() and not metadata.get("idle_is_hover",False):
                    continue
            if clip=="peck" and self.locomotion!="ground":
                continue
            if not isinstance(item,dict):
                raise EngineError(f"Invalid animation {clip}.")
            dirs={}
            for k,files in item.items():
                try: direction=int(k)%8
                except (ValueError,TypeError):
                    raise EngineError("Invalid sprite direction.") from None
                if not isinstance(files,list) or not files:
                    continue
                dirs[direction]=[_relative(directory,p) for p in files]
            if dirs:
                self.clips[clip]=dirs
        if "walk" not in self.clips:
            raise EngineError(f"Prey {ident} has no movement animation.")
        if metadata.get("directions",8)!=8 or len(self.clips["walk"])<4:
            raise EngineError(f"Prey {ident} needs at least four of eight movement directions.")
        self.has_run="run" in self.clips
        self.has_idle="idle" in self.clips
        self.has_peck="peck" in self.clips
        self.sprite_fps=float(metadata.get("fps",24))
        if not math.isfinite(self.sprite_fps) or self.sprite_fps<=0:
            raise EngineError("Invalid sprite fps.")
        ref_dir=self.clips["walk"].get(0,next(iter(self.clips["walk"].values())))
        ref_path=ref_dir[0]
        self.source_size,bbox=_frame_bounds(ref_path,ref_path.stat().st_mtime_ns)
        if bbox is None:
            raise EngineError("Empty movement sprite.")
        w,h=self.source_size
        pivot=metadata.get("pivot",(.5,.5))
        if isinstance(pivot,(list,tuple)) and len(pivot)==2:
            px,py=map(float,pivot)
            if max(abs(px),abs(py))>1.:
                px/=w
                py/=h
            if not (0<=px<=1 and 0<=py<=1):
                raise EngineError("Sprite pivot outside canvas.")
            self.pivot=(px,py)
        else:
            self.pivot=(.5,.5)
        declared=metadata.get("body_width_px",metadata.get("body_length_px",0))
        try: declared=float(declared)
        except (ValueError,TypeError): declared=0
        body_width=declared if math.isfinite(declared) and declared>0 else bbox[2]-bbox[0]
        self.size_fraction=settings["size_fraction"]*PREY_SCALE.get(self.directory.name, SPECIES_SCALE[self.kind])
        self.factor=self.size_fraction*self.width/max(1.,body_width)
        self.factor=min(self.factor,max(self.width,self.height)*1.5/max(w,h))
        self.size_fraction=self.factor*body_width/self.width
        self._bounds_by_direction={}
        # Compute conservative full-animation alpha extents in each authored
        # heading; the tail counts in collision/exit planning but not body size.
        max_radius=0.
        for dirs in self.clips.values():
            for d,frames in dirs.items():
                for path in set(frames):
                    size,b=_frame_bounds(path,path.stat().st_mtime_ns)
                    if size!=self.source_size or b is None:
                        raise EngineError(f"Invalid sprite canvas/alpha in {ident}: {path.name}")
                    rect=tuple(float(v) for v in b)
                    self._bounds_by_direction[d]=_rect_union(self._bounds_by_direction[d],rect) if d in self._bounds_by_direction else rect
        for rect in self._bounds_by_direction.values():
            for x,y in ((rect[0],rect[1]),(rect[0],rect[3]),(rect[2],rect[1]),(rect[2],rect[3])):
                max_radius=max(max_radius,math.hypot(x-w*self.pivot[0],y-h*self.pivot[1])*self.factor)
        self.margins=(max_radius/self.width+.025,max_radius/self.height+.025)
        pixels=max(1,int(self.size_fraction*self.width)**2*2)
        n=max(1,len(settings.get("prey_ids",[])))
        self._sprite=functools.lru_cache(maxsize=max(1,min(160,(64*1024*1024)//(pixels*4*n))))(self._load_sprite)
        self._rotated=functools.lru_cache(maxsize=max(1,min(220,(96*1024*1024)//(pixels*7*n))))(self._rotate_sprite)
        self.shadow_enabled=bool(metadata.get("shadow",self.locomotion=="ground"))
        sw=max(3,round(self.size_fraction*self.width*.75));sh=max(3,round(sw*.35))
        shadow=Image.new("RGBA",(sw,sh))
        ImageDraw.Draw(shadow).ellipse((sw*.1,sh*.17,sw*.9,sh*.83),fill=(13,12,10,36 if self.locomotion=="flight" else 75))
        self.shadow=shadow.filter(ImageFilter.GaussianBlur(max(1,sw*.035)))

    def _select(self,state):
        x,y,direction,clip,phase,elapsed,angle=state
        dirs=self.clips.get(clip) or self.clips["walk"]
        if direction not in dirs:
            direction=min(dirs,key=lambda d:min((d-direction)%8,(direction-d)%8))
        frames=dirs[direction]
        index=(int(elapsed*self.sprite_fps) if clip in ("idle","peck") else int(phase*self.sprite_fps) if self.locomotion=="flight" else int(phase*len(frames)))%len(frames)
        residual=(math.degrees(angle)-direction*45+180)%360-180
        residual=max(-24,min(24,int(round(residual/3.)*3)))
        return frames[index],direction,residual

    def collision_rect(self,state):
        x,y,*_=state
        _,direction,residual=self._select(state)
        b=self._bounds_by_direction[direction]
        w,h=self.source_size
        a=math.radians(residual)
        ca,sa=math.cos(a),math.sin(a)
        points=[]
        for cx,cy in ((b[0],b[1]),(b[0],b[3]),(b[2],b[1]),(b[2],b[3])):
            dx=(cx-w*self.pivot[0])*self.factor
            dy=(cy-h*self.pivot[1])*self.factor
            points.append((x+(ca*dx+sa*dy)/self.width,y+(-sa*dx+ca*dy)/self.height))
        return (min(p[0] for p in points),min(p[1] for p in points),
                max(p[0] for p in points),max(p[1] for p in points))

    def _load_sprite(self,path):
        with Image.open(path) as img:
            s=img.convert("RGBA")
        if s.size!=self.source_size:
            raise EngineError("Sprite frames must share a canvas size.")
        a=s.getchannel("A")
        bbox=a.getbbox()
        if bbox is None:
            raise EngineError("Empty sprite frame.")
        # Alpha-tight crop before scaling avoids resizing large empty canvases.
        # Keep the original body/pivot reference, including negative offsets.
        l=max(0,bbox[0]-2);t=max(0,bbox[1]-2)
        r=min(s.width,bbox[2]+2);b=min(s.height,bbox[3]+2)
        ax=s.width*self.pivot[0]-l; ay=s.height*self.pivot[1]-t
        s=s.crop((l,t,r,b))
        if self.settings["contrast"]=="high":
            a=s.getchannel("A")
            rgb=ImageEnhance.Contrast(s.convert("RGB")).enhance(1.23)
            rgb=ImageEnhance.Color(rgb).enhance(.88)
            rgb.putalpha(a)
            s=rgb
        width=max(1,round(s.width*self.factor));height=max(1,round(s.height*self.factor))
        return s.resize((width,height),R.LANCZOS),ax*width/s.width,ay*height/s.height

    def _rotate_sprite(self,path,residual):
        sprite,ox,oy=self._sprite(path)
        if residual==0:
            return sprite,ox,oy
        rotated=sprite.rotate(residual,resample=R.BICUBIC,expand=True)
        theta=math.radians(residual)
        dx=ox-sprite.width/2
        dy=oy-sprite.height/2
        return (rotated,rotated.width/2+math.cos(theta)*dx+math.sin(theta)*dy,
                rotated.height/2-math.sin(theta)*dx+math.cos(theta)*dy)

    def draw_shadow(self,frame,state):
        if self.shadow_enabled:
            x,y,*_=state
            px=x*self.width;py=y*self.height
            frame.paste(self.shadow,(round(px-self.shadow.width/2),round(py-self.shadow.height*.45)),self.shadow)

    def draw(self,frame,state):
        x,y,*_=state
        path,_,residual=self._select(state)
        sprite,anchor_x,anchor_y=self._rotated(path,residual)
        frame.paste(sprite,(round(x*self.width-anchor_x),round(y*self.height-anchor_y)),sprite)


class Renderer:
    def __init__(self,root,settings,plan_until=None,cancel=None):
        root=Path(root)
        self.settings=settings
        self.width=settings["width"];self.height=settings["height"]
        catalog=_assets(root,"prey")
        self.sprites={ident:PreySprite(ident,*catalog[ident],settings) for ident in settings["prey_ids"]}
        # Legacy attributes for existing callers.
        first=self.sprites[settings["prey_id"]]
        self.prey_dir=first.directory;self.prey=first.metadata
        self.scene_dir,self.scene=_assets(root,"scenes")[settings["scene_id"]]
        self.background_path=_relative(self.scene_dir,self.scene.get("background","background.jpg"))
        with Image.open(self.background_path) as img:
            self.background=ImageOps.fit(img.convert("RGB"),(self.width,self.height),method=R.LANCZOS)
        self.overlay=None
        if isinstance(self.scene.get("overlay"),str):
            with Image.open(_relative(self.scene_dir,self.scene["overlay"])) as img:
                self.overlay=ImageOps.fit(img.convert("RGBA"),(self.width,self.height),method=R.LANCZOS)
        self.timeline=Timeline(settings,self.scene,sprites=self.sprites,plan_until=plan_until,cancel=cancel)
        self._last_visible_time=None
        self._last_visible_states=[]

    def visible_states(self,t):
        # Only cache the exact last instant, not an unbounded frame timeline.
        if t!=self._last_visible_time:
            active=[(e,s) for e,s in self.timeline.states(t)
                    if _visible_rect(self.sprites[e.prey_id].collision_rect(s))]
            active.sort(key=lambda item:(item[1][1],item[0].object_id))
            self._last_visible_time=t
            self._last_visible_states=active
        return self._last_visible_states

    def render(self,t):
        frame=self.background.copy()
        active=self.visible_states(t)
        for e,s in active:
            self.sprites[e.prey_id].draw_shadow(frame,s)
        for e,s in active:
            self.sprites[e.prey_id].draw(frame,s)
        if self.overlay is not None:
            frame.paste(self.overlay,(0,0),self.overlay)
        return frame


def render_frame(root,settings,seconds) -> Image.Image:
    settings=validate_settings(settings,root)
    try:
        t=float(seconds)
    except (TypeError,ValueError):
        raise EngineError("Invalid frame time.") from None
    if not math.isfinite(t):
        raise EngineError("Invalid frame time.")
    encoded_duration=max(1,round(settings["duration_seconds"]*settings["fps"]))/settings["fps"]
    t=max(0,min(t,max(0,encoded_duration-1/settings["fps"])))
    # Stop planning new entrances after this frame, but use the real future
    # block/outro deadlines for every candidate. Thus the visible prefix
    # matches an export with identical settings, even for a 20-minute video.
    return Renderer(root,settings,plan_until=t+1/settings["fps"]).render(t)


def find_ffmpeg(root):
    root=Path(root)
    candidates=[root/"bin"/"ffmpeg.exe",root/"bin"/"ffmpeg"]
    for exe in candidates:
        if exe.is_file():
            return str(exe.resolve())
    path=shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError,RuntimeError):
        pass
    raise EngineError("FFmpeg not found. Install imageio-ffmpeg or put ffmpeg in PATH/bin.")


def _sha(path):
    h=hashlib.sha256()
    with open(path,"rb") as f:
        for block in iter(lambda:f.read(1024*1024),b""):
            h.update(block)
    return h.hexdigest()


# Hardware capability is an actual encoder initialization, not the advertised
# FFmpeg encoder list (which can include NVENC even with a missing driver).
# Keep a short-lived failure cache so temporarily busy NVENC sessions recover.
_NVENC_CACHE={}
_NVENC_LOCK=threading.Lock()
_NVENC_ARGS=["-c:v","h264_nvenc","-preset","p5","-tune","hq","-rc","vbr","-cq","18","-b:v","0"]
_CPU_ARGS=["-c:v","libx264","-preset","fast","-crf","18"]
# Metadata-only filter: without it FFmpeg can insert a YUV->RGB->YUV
# conversion because rawvideo carries no input color-space/range metadata.
_NV12_FILTER_ARGS=["-vf","setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709","-pix_fmt","nv12"]
_NV12_H264_ARGS=["-chroma_sample_location","center","-bsf:v","h264_metadata=chroma_sample_loc_type=1"]


def _subprocess_options():
    return {"creationflags":subprocess.CREATE_NO_WINDOW} if os.name=="nt" else {}


@functools.lru_cache(maxsize=1)
def _gpu_fingerprint():
    # The local GPU UUID is used only as a hashed cache key, not published.
    # Driver updates/device changes naturally invalidate after a studio restart.
    exe=shutil.which("nvidia-smi")
    if exe:
        try:
            r=subprocess.run([exe,"--query-gpu=name,driver_version,uuid","--format=csv,noheader"],
                             stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                             encoding="utf-8",errors="replace",timeout=3,**_subprocess_options())
            if r.returncode==0 and r.stdout.strip():
                raw=r.stdout.strip()
                names=[]
                for row in raw.splitlines():
                    parts=[part.strip() for part in row.split(",")]
                    names.append(" · ".join(parts[:2]))
                return hashlib.sha256(raw.encode("utf-8")).hexdigest(),"; ".join(names)
        except (OSError,subprocess.SubprocessError):
            pass
    visible=os.environ.get("CUDA_VISIBLE_DEVICES","")
    return hashlib.sha256(("unknown:"+visible).encode()).hexdigest(),""


def probe_nvenc(ffmpeg):
    """Return (usable, reason) after a real three-frame H.264 GPU null encode.

    FFmpeg executable/version fingerprint and GPU identity key the in-process
    capability cache. A successful probe is valid for five minutes; failures
    are only cached briefly to recover from transient driver/session pressure.
    """
    path=Path(ffmpeg)
    try:
        path=path.resolve(strict=True)
        stat=path.stat()
        file_id=(str(path),stat.st_size,stat.st_mtime_ns)
    except OSError:
        file_id=(str(ffmpeg),0,0)
    gpu_key,gpu_name=_gpu_fingerprint()
    key=(*file_id,gpu_key)
    with _NVENC_LOCK:
        now=time.monotonic()
        cached=_NVENC_CACHE.get(key)
        if cached and now-cached[0]<(300 if cached[1] else 12):
            return cached[1],cached[2]
        command=[str(ffmpeg),"-hide_banner","-loglevel","error","-nostdin",
                 "-f","lavfi","-i","color=c=black:s=320x180:r=30",
                 "-frames:v","3","-vf","scale=out_color_matrix=bt709,format=yuv420p",
                 *_NVENC_ARGS,"-an","-f","null","-"]
        try:
            check=subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                                 encoding="utf-8",errors="replace",timeout=15,
                                 **_subprocess_options())
            ok=check.returncode==0
            reason=("NVENC hardware encode verified"+(" ("+gpu_name+")" if gpu_name else "")
                    if ok else (check.stderr.strip()[-1200:] or "NVENC probe returned an error"))
        except (OSError,subprocess.SubprocessError) as exc:
            ok=False;reason=f"NVENC probe failed: {exc}"
        _NVENC_CACHE[key]=(time.monotonic(),ok,reason)
        return ok,reason


def _probe_nv12_stream(ffmpeg,raw,settings):
    # Verify the actual raw input, metadata-only filter and H.264 VUI bitstream
    # filter on the selected FFmpeg build before enabling the direct path.
    args=[ffmpeg,"-hide_banner","-loglevel","error","-nostdin",
          "-f","rawvideo","-pixel_format","nv12","-video_size",f"{settings['width']}x{settings['height']}",
          "-framerate",str(settings["fps"]),"-i","pipe:0","-frames:v","1",
          *_NV12_FILTER_ARGS,*_NVENC_ARGS,*_NV12_H264_ARGS,
          "-color_range","tv","-colorspace","bt709","-color_primaries","bt709","-color_trc","bt709",
          "-an","-f","null","-"]
    check=subprocess.run(args,input=raw,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=15,**_subprocess_options())
    if check.returncode:
        raise EngineError("NV12 encoder preflight failed: "+check.stderr.decode("utf8",errors="replace")[-500:])


def _prepare_backends(renderer,settings,ffmpeg,cancel=None):
    """Select and preflight both components before writing the first frame.

    Forced GPU requires an actual GPU compositor and NVENC. Automatic mode
    may choose them independently, but never changes backend mid-render.
    """
    mode=settings["compute_backend"]
    result={"compute_backend":mode,"render_backend":"cpu","encoder_backend":"libx264",
            "backend_notes":[],"gpu_info":None,"input_pixel_format":"rgb24"}
    if mode=="cpu":
        result["backend_notes"].append("CPU composition and libx264 selected explicitly.")
        return None,result
    if cancel and cancel():
        raise RenderCancelled("Rendering cancelled.")
    nvenc_ok,encoder_note=probe_nvenc(ffmpeg)
    if nvenc_ok:
        result["encoder_backend"]="h264_nvenc"
        result["backend_notes"].append(encoder_note)
    else:
        result["backend_notes"].append("NVENC unavailable: "+encoder_note)
        if mode=="gpu":
            raise EngineError("GPU mode requires usable NVENC. "+encoder_note+" Choose CPU or Auto to retry.")
    compositor=None
    try:
        from .gpu_compositor import GpuCompositor
        compositor=GpuCompositor(renderer)
        # Use a real frame with prey where possible (not merely a blank WebGPU
        # context), ensuring texture upload, rendering and readback all work.
        sample=compositor.render(renderer.timeline.representative_time())
        if not isinstance(sample,Image.Image) or sample.mode!="RGB" or sample.size!=(settings["width"],settings["height"]):
            raise EngineError("GPU compositor returned an invalid RGB frame.")
        info=getattr(compositor,"info",None)
        if not isinstance(info,dict): info={"renderer":str(getattr(compositor,"renderer_name","GPU"))}
        # Only simple serializable strings; don't leak private paths or UUIDs.
        result["gpu_info"]={str(k):str(v) for k,v in info.items() if k in ("renderer","vendor","version","backend","adapter_type")}
        result["render_backend"]="gpu"
        result["backend_notes"].append("GPU composition verified: "+result["gpu_info"].get("renderer","hardware"))
        if nvenc_ok:
            try:
                raw=compositor.render_nv12(renderer.timeline.representative_time())
                expected=settings["width"]*settings["height"]*3//2
                if not isinstance(raw,bytes) or len(raw)!=expected:
                    raise EngineError("GPU NV12 preflight returned an invalid frame.")
                _probe_nv12_stream(ffmpeg,raw,settings)
                result["input_pixel_format"]="nv12"
                result["backend_notes"].append("GPU NV12 conversion and encoder verified; metadata-only setparams, no CPU RGB-to-YUV filter.")
            except Exception as exc:
                # A functioning RGB GPU compositor remains a valid GPU mode.
                # Pixel path selection is final before any frame is written.
                result["backend_notes"].append("GPU NV12 unavailable; using GPU RGB and FFmpeg conversion: "+(str(exc).strip()[-500:] or type(exc).__name__))
        return compositor,result
    except Exception as exc:
        if compositor is not None:
            try: compositor.close()
            except Exception: pass
        reason=str(exc).strip()[-1200:] or type(exc).__name__
        result["backend_notes"].append("GPU composition unavailable: "+reason)
        if mode=="gpu":
            raise EngineError("GPU mode requires a working hardware compositor. "+reason+" Choose CPU or Auto to retry.") from exc
        return None,result


def render_video(root,settings,output:Path,progress=None,cancel=None) -> dict:
    """Render CFR MP4 with preflight-selected composition/encoding backends.

    progress(percent,message) remains backwards compatible. Actual backend
    details and measured render/encode throughput are returned and manifested.
    Never switch backend after a job has started writing frames.
    """
    begin=time.monotonic()
    root=Path(root)
    settings=validate_settings(settings,root)
    output=Path(output)
    if output.suffix.lower()!=".mp4":
        raise EngineError("Output filename must end with .mp4.")
    if cancel and cancel():
        raise RenderCancelled("Rendering cancelled.")
    output.parent.mkdir(parents=True,exist_ok=True)
    if progress: progress(0,"Подготовка сцены и проверка оборудования")
    renderer=Renderer(root,settings,cancel=cancel)
    ffmpeg=find_ffmpeg(root)
    compositor,backend=_prepare_backends(renderer,settings,ffmpeg,cancel=cancel)
    try:
        return _encode_prepared(root,settings,output,renderer,ffmpeg,compositor,backend,
                                begin,progress,cancel)
    finally:
        if compositor is not None:
            try: compositor.close()
            except Exception: pass


def _encode_prepared(root,settings,output,renderer,ffmpeg,compositor,backend,begin,progress,cancel):
    fps=settings["fps"]
    nframes=max(1,round(settings["duration_seconds"]*fps))
    final_thumb=output.with_suffix(".png")
    final_manifest=output.with_suffix(".manifest.json")
    encoder_backend=backend["encoder_backend"]
    renderer_backend=backend["render_backend"]
    args_video=_NVENC_ARGS if encoder_backend=="h264_nvenc" else _CPU_ARGS
    frame_renderer=compositor if compositor is not None else renderer
    pixel_format=backend.get("input_pixel_format","rgb24")
    backend_label=f"{renderer_backend.upper()} / {encoder_backend} / {pixel_format.upper()}"
    direct_nv12=pixel_format=="nv12"
    frame_bytes=(frame_renderer.render_nv12 if direct_nv12 else lambda t:frame_renderer.render(t).tobytes())
    empty_bytes=None
    static_frames=0
    render_seconds=0.
    pipe_seconds=0.
    drain_seconds=0.
    if progress:
        progress(0,"Рендер: "+backend_label)
    # Separate temporary directory prevents partial artifacts surviving cancellation.
    proc=None
    if progress:
        progress(0,"Подготовка рендера")
    with tempfile.TemporaryDirectory(prefix=".cattv-",dir=output.parent) as tmp:
        temp_path=Path(tmp)
        video=temp_path/"video.mp4"
        thumbnail=temp_path/"thumbnail.png"
        manifest=temp_path/"manifest.json"
        # Check free space with a conservative preliminary allowance. CRF file
        # size is data-dependent, so periodically check during encoding as well.
        if shutil.disk_usage(output.parent).free < 20*1024*1024:
            raise EngineError("Not enough free disk space for rendering.")
        command=[ffmpeg,"-hide_banner","-loglevel","error","-nostdin","-y",
                 "-f","rawvideo","-pixel_format",pixel_format,
                 "-video_size",f"{settings['width']}x{settings['height']}",
                 "-framerate",str(fps),"-i","pipe:0",
                 *(_NV12_FILTER_ARGS if direct_nv12 else ["-vf","scale=out_color_matrix=bt709,format=yuv420p"]),
                 *args_video,
                 "-color_range","tv",
                 *(_NV12_H264_ARGS if direct_nv12 else []),
                 "-color_primaries","bt709","-color_trc","bt709",
                 "-colorspace","bt709","-movflags","+faststart",
                 "-an",str(video)]
        log_path=temp_path/"ffmpeg.log"
        with log_path.open("w+b") as log:
            try:
                opts=_subprocess_options()
                proc=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
                                      stderr=log,**opts)
                last_update=-1.
                frame_begin=time.monotonic()
                for i in range(nframes):
                    if cancel and cancel():
                        raise RenderCancelled("Rendering cancelled.")
                    try:
                        frame_start=time.monotonic()
                        t=i/fps
                        empty=not renderer.visible_states(t)
                        if empty and empty_bytes is not None:
                            raw=empty_bytes
                            static_frames+=1
                        else:
                            raw=frame_bytes(t)
                            if empty:
                                empty_bytes=raw
                        render_seconds+=time.monotonic()-frame_start
                    except Exception as exc:
                        if compositor is not None:
                            raise EngineError("GPU composition failed mid-render; no backend was switched. Choose CPU to retry: "+str(exc)) from exc
                        raise
                    try:
                        write_start=time.monotonic()
                        proc.stdin.write(raw)
                        pipe_seconds+=time.monotonic()-write_start
                    except (BrokenPipeError,OSError):
                        raise EngineError("FFmpeg "+encoder_backend+" stopped receiving frames. Choose CPU to retry." if encoder_backend=="h264_nvenc" else "FFmpeg stopped receiving frames.") from None
                    now=time.monotonic()
                    if progress and (i==nframes-1 or now-last_update>.45):
                        progress(min(94. if settings["sound_enabled"] else 98.,(94. if settings["sound_enabled"] else 100.)*(i+1)/nframes),
                                 f"{backend_label} · {(i+1)/max(.001,now-frame_begin):.1f} FPS · Кадры {i+1:,} / {nframes:,}")
                        last_update=now
                    if i%max(1,fps*5)==0 and shutil.disk_usage(output.parent).free<10*1024*1024:
                        raise EngineError("Free disk space exhausted; render cancelled.")
                drain_start=time.monotonic()
                proc.stdin.close()
                if progress: progress(94 if settings["sound_enabled"] else 98,backend_label+" · Завершение MP4")
                while proc.poll() is None:
                    if cancel and cancel():
                        raise RenderCancelled("Rendering cancelled.")
                    time.sleep(.08)
                if proc.returncode != 0:
                    raise EngineError("FFmpeg "+encoder_backend+" encoding failed; choose CPU to retry." if encoder_backend=="h264_nvenc" else "FFmpeg encoding failed.")
                if not video.is_file() or video.stat().st_size==0:
                    raise EngineError("FFmpeg did not create an output file.")
                drain_seconds=time.monotonic()-drain_start
                video_elapsed=max(.001,time.monotonic()-frame_begin)
                achieved_fps=nframes/video_elapsed
            except (OSError, EngineError) as exc:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try: proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill();proc.wait()
                if proc is not None and proc.stdin:
                    try: proc.stdin.close()
                    except OSError: pass
                if isinstance(exc,RenderCancelled):
                    raise
                log.flush();log.seek(0)
                message=log.read().decode("utf-8",errors="replace")[-2000:].strip()
                raise EngineError(f"{exc}\n{message}".strip()) from exc
            finally:
                # Covers unexpected callback errors or interruption.
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if cancel and cancel():
            raise RenderCancelled("Rendering cancelled.")
        stage_timings={"compose_and_pack_seconds":round(render_seconds,3),
                       "pipe_write_seconds":round(pipe_seconds,3),
                       "encoder_drain_seconds":round(drain_seconds,3),
                       "static_frames_reused":static_frames,
                       "raw_bytes_per_frame":settings["width"]*settings["height"]*3//(2 if direct_nv12 else 1)}
        events=renderer.timeline.manifest_events()
        audio_info={"enabled":False}
        if settings["sound_enabled"]:
            from .audio import render_audio, audio_provenance, AudioCancelled
            # 16-bit stereo PCM uses 176400 B/s; reserve the WAV and a second
            # complete muxed MP4 in addition to the already encoded video.
            required=int(nframes/fps*176400)+int(video.stat().st_size*1.2)+40*1024*1024
            if shutil.disk_usage(output.parent).free<required:
                raise EngineError("Not enough free disk space for audio and MP4 mux.")
            if progress: progress(95,"Сведение записей животных")
            wav=temp_path/"animals.wav"
            try:
                render_audio(root,dict(settings,duration_seconds=nframes/fps),events,wav,cancel=cancel)
            except AudioCancelled as exc:
                raise RenderCancelled("Rendering cancelled.") from exc
            if cancel and cancel():
                raise RenderCancelled("Rendering cancelled.")
            muxed=temp_path/"video_with_sound.mp4"
            if progress: progress(98,backend_label+" · Добавление звука в MP4")
            args=[ffmpeg,"-hide_banner","-loglevel","error","-nostdin","-y",
                  "-i",str(video),"-i",str(wav),"-map","0:v:0","-map","1:a:0",
                  "-c:v","copy","-c:a","aac","-b:a","128k","-ar","44100",
                  "-ac","2","-t",f"{nframes/fps:.9f}","-movflags","+faststart",str(muxed)]
            with log_path.open("w+b") as log:
                mux=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=log,**opts)
                try:
                    while mux.poll() is None:
                        if cancel and cancel():
                            raise RenderCancelled("Rendering cancelled.")
                        time.sleep(.08)
                    if mux.returncode!=0 or not muxed.is_file() or muxed.stat().st_size==0:
                        log.flush();log.seek(0)
                        message=log.read().decode("utf8",errors="replace")[-1000:]
                        raise EngineError(f"Audio mux failed: {message}")
                finally:
                    if mux.poll() is None:
                        mux.kill();mux.wait()
            video=muxed
            audio_info={"enabled":True,"volume":settings["sound_volume"],"sample_rate":44100,
                        "codec":"aac","channels":2,"provenance":audio_provenance(root,settings)}
        rep=renderer.timeline.representative_time()
        # Snap to an encoded frame, not an arbitrary simulation instant.
        rep=round(rep*fps)/fps
        rep=min(rep,(nframes-1)/fps)
        try:
            frame_renderer.render(rep).save(thumbnail,"PNG")
        except Exception as exc:
            if compositor is not None:
                raise EngineError("GPU composition failed while saving thumbnail; no backend was switched. Choose CPU to retry: "+str(exc)) from exc
            raise
        payload={
            "schema_version":3,"settings":settings,"frames":nframes,
            "schedule":{"active_start":renderer.timeline.active_start,
                        "active_end":renderer.timeline.active_end,
                        "prey_mode":settings["prey_mode"],
                        "species_interval_seconds":settings["species_interval_seconds"],
                        "pauses_adjusted":settings["pauses_adjusted"],
                        "episode_count":len(renderer.timeline.episodes),
                        "notice":("No complete natural entrance and exit fits these settings; increase duration or speed, or reduce size/pauses." if not renderer.timeline.episodes else None)},
            "duration_seconds":nframes/fps,"thumbnail_time":rep,
            "elapsed_seconds":round(time.monotonic()-begin,3),
            **backend,"render_fps":round(achieved_fps,2),
            "video_render_seconds":round(video_elapsed,3),"stage_timings":stage_timings,
            "assets":{"prey_id":settings["prey_id"],"prey_ids":settings["prey_ids"],"scene_id":settings["scene_id"],
                      "prey_metadata_sha256s":{i:_sha(sprite.directory/"meta.json") for i,sprite in renderer.sprites.items()},
                      "prey_metadata_sha256":_sha(renderer.prey_dir/"meta.json"),
                      "scene_metadata_sha256":_sha(renderer.scene_dir/"scene.json"),
                      "background_sha256":_sha(renderer.background_path),
                      "credits":[dict(kind=k,id=ident,**{name:data[name]
                          for name in ("author","license","license_id","license_url",
                                       "source_url","original_sha256","modifications",
                                       "attribution","attribution_text")
                          if name in data})
                          for k,ident,data in (
                           *((("prey",ident,sprite.metadata) for ident,sprite in renderer.sprites.items())),
                           ("scene",settings["scene_id"],renderer.scene))]},
            "timeline":events,"audio":audio_info,
            "video_sha256":_sha(video),
        }
        manifest.write_text(json.dumps(payload,indent=2,ensure_ascii=False),encoding="utf-8")
        # Rename only once full render and artifact generation succeeds.
        os.replace(thumbnail,final_thumb)
        os.replace(manifest,final_manifest)
        os.replace(video,output)
    if progress:
        progress(100,backend_label+" · Готово")
    return {"video":str(output.resolve()),"thumbnail":str(final_thumb.resolve()),
            "manifest":str(final_manifest.resolve()),"frames":nframes,
            "duration_seconds":nframes/fps,"settings":settings,**backend,
            "render_fps":round(achieved_fps,2),"video_render_seconds":round(video_elapsed,3),"stage_timings":stage_timings,
            "elapsed_seconds":round(time.monotonic()-begin,3)}
