"""Hardware WebGPU sprite compositor using the existing deterministic Renderer.

PNG decoding, alpha-tight cropping and static colour preparation remain on CPU.
All per-frame scaling, rotation, rasterization, blending, shadows and overlays
are GPU operations. Only the final RGB frame is read back for FFmpeg.
"""
from __future__ import annotations

from collections import OrderedDict
import math
import struct

import numpy as np
from PIL import Image, ImageEnhance

from .engine import _visible_rect


class GPUUnavailable(RuntimeError):
    """No suitable hardware GPU/device could be initialized."""


def _device():
    try:
        import wgpu
        # High-performance chooses a discrete adapter when one is available.
        adapter = wgpu.gpu.request_adapter_sync(power_preference="high-performance")
        if adapter is None:
            raise GPUUnavailable("No WebGPU hardware adapter was found.")
        data = dict(adapter.info)
        desc = " ".join(str(data.get(k,"")) for k in ("vendor", "device", "description")).lower()
        if str(data.get("adapter_type","")).lower() in {"cpu", "unknown"} or any(
            name in desc for name in ("llvmpipe", "swiftshader", "software", "basic render", "lavapipe", "warp")
        ):
            raise GPUUnavailable(f"Software adapter rejected: {data.get('device', data)}")
        device = adapter.request_device_sync()
        details = {
            "renderer": str(data.get("device") or data.get("description")),
            "vendor": str(data.get("vendor","")),
            "version": str(data.get("description","")),
            "backend": str(data.get("backend_type","")),
            "adapter_type": str(data.get("adapter_type","")),
        }
        return wgpu, device, details
    except GPUUnavailable:
        raise
    except Exception as exc:
        raise GPUUnavailable(f"GPU initialization failed: {exc}") from exc


def probe_gpu():
    """Return actual hardware adapter identity after creating a real device."""
    _, device, info = _device()
    try:
        return info
    finally:
        device.destroy()


_SHADER = """
struct VertexOut {
    @builtin(position) position: vec4f,
    @location(0) uv: vec2f,
};
@vertex
fn vs_main(@location(0) p: vec2f, @location(1) uv: vec2f) -> VertexOut {
    var out: VertexOut;
    out.position = vec4f(p, 0.0, 1.0);
    out.uv = uv;
    return out;
}
@group(0) @binding(0) var tex: texture_2d<f32>;
@group(0) @binding(1) var samp: sampler;
@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4f {
    return textureSample(tex, samp, in.uv);
}
"""


# Packed NV12: one byte/pixel luma followed by interleaved U,V for each
# centered 2x2 pixel block. One compute invocation owns one u32, so no
# overlapping writes or byte-address storage extensions are required.
_NV12_SHADER = """
@group(0) @binding(0) var src: texture_2d<f32>;
@group(0) @binding(1) var<storage,read_write> dst: array<u32>;
fn rgb_at(i: u32, w: u32) -> vec3f {
    return textureLoad(src, vec2i(i32(i % w), i32(i / w)), 0).rgb;
}
fn y_byte(rgb: vec3f) -> u32 {
    return u32(clamp(floor(16.0 + 219.0 * dot(rgb, vec3f(0.2126,0.7152,0.0722)) + 0.5),16.0,235.0));
}
fn uv_pair(block: u32, w: u32, h: u32) -> u32 {
    // The last packed word may have only one valid UV pair.
    if (block >= (w/2u)*(h/2u)) { return 0u; }
    let pos = (block / (w/2u))*2u*w + (block % (w/2u))*2u;
    let rgb = (rgb_at(pos,w)+rgb_at(pos+1u,w)+rgb_at(pos+w,w)+rgb_at(pos+w+1u,w))*0.25;
    let y = dot(rgb,vec3f(0.2126,0.7152,0.0722));
    let u = u32(clamp(floor(128.0 + 224.0 * (rgb.b-y)/1.8556 + 0.5),16.0,240.0));
    let v = u32(clamp(floor(128.0 + 224.0 * (rgb.r-y)/1.5748 + 0.5),16.0,240.0));
    return u | (v<<8u);
}
@compute @workgroup_size(64)
fn convert(@builtin(global_invocation_id) gid: vec3u) {
    let dims = textureDimensions(src);
    let w = dims.x;
    let h = dims.y;
    let y_words = w*h/4u;
    let index = gid.x;
    if (index >= (w*h*3u/2u+3u)/4u) { return; }
    if (index < y_words) {
        let p = index*4u;
        dst[index] = y_byte(rgb_at(p,w)) | (y_byte(rgb_at(p+1u,w))<<8u) |
                     (y_byte(rgb_at(p+2u,w))<<16u) | (y_byte(rgb_at(p+3u,w))<<24u);
    } else {
        let block=(index-y_words)*2u;
        dst[index]=uv_pair(block,w,h) | (uv_pair(block+1u,w,h)<<16u);
    }
}
"""


class GpuCompositor:
    """GPU drawing adapter; reuse the CPU renderer's immutable scene/timeline.

    Straight-alpha PNG input is premultiplied before upload for correct
    filtering. A fixed, bounded LRU keeps uploaded original sprite textures;
    no per-angle/per-size CPU image cache. Sampling uses linear filtering
    rather than Pillow's Lanczos/Bicubic; positions and layering match.
    """
    MAX_CACHE_BYTES = 256 * 1024 * 1024
    MAX_CACHE_ITEMS = 1800

    def __init__(self, renderer):
        self.cpu = renderer
        self.width, self.height = renderer.width, renderer.height
        self.background = renderer.background
        self.timeline = renderer.timeline
        self.sprites = renderer.sprites
        self.scene = renderer.scene
        self._cache = OrderedDict()
        self._cache_size = 0
        self._fixed = []
        self._closed = False
        self.device = None
        self.target = None
        self.vertex_buffer = None
        self.staging = None
        self.nv12_storage = None
        self.nv12_staging = None
        self.nv12_pipeline = None
        self._empty_nv12 = None
        try:
            self.wgpu, self.device, self.info = _device()
            self.renderer_name = self.info["renderer"]
            d, w = self.device, self.wgpu
            module = d.create_shader_module(code=_SHADER)
            self.pipeline = d.create_render_pipeline(
                layout="auto",
                vertex={"module": module, "entry_point": "vs_main", "buffers": [{
                    "array_stride": 16, "step_mode": "vertex", "attributes": [
                        {"format": "float32x2", "offset": 0, "shader_location": 0},
                        {"format": "float32x2", "offset": 8, "shader_location": 1},
                    ]
                }]},
                primitive={"topology": "triangle-strip", "cull_mode": "none"},
                fragment={"module": module, "entry_point": "fs_main", "targets": [{
                    "format": "rgba8unorm",
                    "blend": {
                        "color": {"src_factor": "one", "dst_factor": "one-minus-src-alpha", "operation": "add"},
                        "alpha": {"src_factor": "one", "dst_factor": "one-minus-src-alpha", "operation": "add"},
                    },
                }]},
            )
            self.sampler = d.create_sampler(mag_filter="linear", min_filter="linear",
                                            address_mode_u="clamp-to-edge", address_mode_v="clamp-to-edge")
            self.layout = self.pipeline.get_bind_group_layout(0)
            self.target = d.create_texture(size=(self.width,self.height,1), format="rgba8unorm",
                                           usage=w.TextureUsage.RENDER_ATTACHMENT | w.TextureUsage.COPY_SRC | w.TextureUsage.TEXTURE_BINDING)
            self.target_view = self.target.create_view()
            # A persistent staging buffer avoids allocating GPU memory and
            # creating a second command encoder for every frame.
            self.row_stride=(self.width*4+255)//256*256
            self.staging=d.create_buffer(size=self.row_stride*self.height,
                usage=w.BufferUsage.COPY_DST | w.BufferUsage.MAP_READ)
            # Two fixed layers and at most five shadows/sprites = 12 quads.
            self.vertex_buffer = d.create_buffer(size=16*4*12,
                usage=w.BufferUsage.VERTEX | w.BufferUsage.COPY_DST)
            self.bg = self._upload(renderer.background.convert("RGBA"), fixed=True)
            self.top = (self._upload(renderer.overlay, fixed=True)
                        if renderer.overlay is not None else None)
            self.shadows = {
                ident: self._upload(sprite.shadow, fixed=True)
                for ident, sprite in self.sprites.items() if sprite.shadow_enabled
            }
            self._empty_frame = None
        except Exception:
            self.close()
            raise

    def _upload(self, img, fixed=False):
        # Premultiplication once per texture: prevents transparent black edges
        # when hardware interpolation mixes opaque/transparent texels.
        rgba = np.array(img.convert("RGBA"), dtype=np.uint8)
        if img.mode == "RGBA":
            a = rgba[...,3:4].astype(np.uint16)
            rgba[...,:3] = ((rgba[...,:3].astype(np.uint16)*a+127)//255).astype(np.uint8)
        w,h = img.size
        texture = self.device.create_texture(size=(w,h,1), format="rgba8unorm",
                usage=self.wgpu.TextureUsage.TEXTURE_BINDING | self.wgpu.TextureUsage.COPY_DST)
        try:
            self.device.queue.write_texture({"texture": texture}, rgba,
                {"offset":0, "bytes_per_row":w*4, "rows_per_image":h}, (w,h,1))
            bind = self.device.create_bind_group(layout=self.layout, entries=[
                {"binding":0, "resource":texture.create_view()},
                {"binding":1, "resource":self.sampler},
            ])
        except Exception:
            texture.destroy()
            raise
        item = (texture, bind, w, h)
        if fixed:
            self._fixed.append(texture)
        return item

    def _sprite(self, sprite, path):
        key = (sprite.ident, path)
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit
        with Image.open(path) as im:
            s = im.convert("RGBA")
        box = s.getchannel("A").getbbox()
        if box is None:
            raise RuntimeError("Empty approved sprite frame.")
        l,t=max(0,box[0]-2),max(0,box[1]-2)
        r,b=min(s.width,box[2]+2),min(s.height,box[3]+2)
        ax,ay=s.width*sprite.pivot[0]-l,s.height*sprite.pivot[1]-t
        s=s.crop((l,t,r,b))
        if sprite.settings["contrast"]=="high":
            a=s.getchannel("A")
            rgb=ImageEnhance.Contrast(s.convert("RGB")).enhance(1.23)
            rgb=ImageEnhance.Color(rgb).enhance(.88)
            rgb.putalpha(a)
            s=rgb
        item=self._upload(s)
        item=(*item, ax, ay)
        self._cache[key]=item
        self._cache_size+=s.width*s.height*4
        return item

    def _evict(self):
        # Eviction only after commands have been submitted/read back; an item
        # referenced by the current draw list must remain valid until then.
        while len(self._cache)>self.MAX_CACHE_ITEMS or self._cache_size>self.MAX_CACHE_BYTES:
            _, item=self._cache.popitem(last=False)
            self._cache_size-=item[2]*item[3]*4
            item[0].destroy()

    def _quad(self, vertices, item, x,y,w,h, ax=0.,ay=0., angle=0.):
        ca,sa=math.cos(angle),math.sin(angle)
        for u,v in ((0.,0.),(1.,0.),(0.,1.),(1.,1.)):
            dx,dy=u*w-ax,v*h-ay
            px=x+ca*dx+sa*dy
            py=y-sa*dx+ca*dy
            vertices.extend((px*2/self.width-1,1-py*2/self.height,u,v))
        return item[1]

    def _ensure_nv12(self):
        """Lazy setup: RGB mode still works when compute/NV12 is unavailable."""
        if self.nv12_pipeline is not None:
            return
        if self.width % 2 or self.height % 2:
            raise ValueError("NV12 requires even frame dimensions.")
        self.nv12_size=self.width*self.height*3//2
        self.nv12_aligned=(self.nv12_size+3)//4*4
        d,w=self.device,self.wgpu
        storage=staging=None
        try:
            module=d.create_shader_module(code=_NV12_SHADER)
            pipeline=d.create_compute_pipeline(layout="auto",compute={
                "module":module,"entry_point":"convert",
            })
            storage=d.create_buffer(size=self.nv12_aligned,
                usage=w.BufferUsage.STORAGE | w.BufferUsage.COPY_SRC)
            staging=d.create_buffer(size=self.nv12_aligned,
                usage=w.BufferUsage.COPY_DST | w.BufferUsage.MAP_READ)
            bind=d.create_bind_group(layout=pipeline.get_bind_group_layout(0),entries=[
                {"binding":0,"resource":self.target_view},
                {"binding":1,"resource":{"buffer":storage,"offset":0,"size":self.nv12_aligned}},
            ])
        except Exception:
            for resource in (storage,staging):
                if resource is not None:
                    try: resource.destroy()
                    except Exception: pass
            raise
        self.nv12_pipeline=pipeline
        self.nv12_bind=bind
        self.nv12_storage=storage
        self.nv12_staging=staging

    def render(self, t):
        return self._render(t,False)

    def render_nv12(self,t):
        """GPU BT.709 limited-range NV12 (centered 4:2:0) bytes for FFmpeg."""
        if self._closed:
            raise RuntimeError("GPU compositor is closed.")
        self._ensure_nv12()
        return self._render(t,True)

    def _render(self, t, nv12):
        if self._closed:
            raise RuntimeError("GPU compositor is closed.")
        if hasattr(self.cpu,"visible_states"):
            active=self.cpu.visible_states(t)
        else:
            active=[(e,s) for e,s in self.timeline.states(t)
                    if _visible_rect(self.sprites[e.prey_id].collision_rect(s))]
            active.sort(key=lambda item:(item[1][1],item[0].object_id))
        if not active:
            if nv12 and self._empty_nv12 is not None:
                return self._empty_nv12
            if not nv12 and self._empty_frame is not None:
                return self._empty_frame.copy()
        vertices=[];binds=[]
        binds.append(self._quad(vertices,self.bg,0,0,self.width,self.height))
        for e,s in active:
            item=self.shadows.get(e.prey_id)
            if item:
                w,h=item[2:4]
                x,y=s[:2]
                binds.append(self._quad(vertices,item,round(x*self.width-w/2),
                    round(y*self.height-h*.45),w,h))
        for e,s in active:
            sprite=self.sprites[e.prey_id]
            path,_,residual=sprite._select(s)
            item=self._sprite(sprite,path)
            _,_,iw,ih,ax,ay=item
            w,h=max(1,round(iw*sprite.factor)),max(1,round(ih*sprite.factor))
            ax,ay=ax*w/iw,ay*h/ih
            x,y=s[:2]
            if residual==0:
                binds.append(self._quad(vertices,item,round(x*self.width-ax),
                    round(y*self.height-ay),w,h))
            else:
                binds.append(self._quad(vertices,item,x*self.width,y*self.height,
                    w,h,ax,ay,math.radians(residual)))
        if self.top is not None:
            binds.append(self._quad(vertices,self.top,0,0,self.width,self.height))
        self.device.queue.write_buffer(self.vertex_buffer,0,struct.pack(f"{len(vertices)}f",*vertices))
        enc=self.device.create_command_encoder()
        rp=enc.begin_render_pass(color_attachments=[{
            "view":self.target_view,"resolve_target":None,
            "load_op":"clear","store_op":"store","clear_value":(0,0,0,1)
        }])
        rp.set_pipeline(self.pipeline)
        rp.set_vertex_buffer(0,self.vertex_buffer)
        for i,bind in enumerate(binds):
            rp.set_bind_group(0,bind)
            rp.draw(4,1,4*i,0)
        rp.end()
        if nv12:
            cp=enc.begin_compute_pass()
            cp.set_pipeline(self.nv12_pipeline)
            cp.set_bind_group(0,self.nv12_bind)
            cp.dispatch_workgroups((self.nv12_aligned//4+63)//64)
            cp.end()
            enc.copy_buffer_to_buffer(self.nv12_storage,0,self.nv12_staging,0,self.nv12_aligned)
            self.device.queue.submit([enc.finish()])
            self.nv12_staging.map_sync(self.wgpu.MapMode.READ)
            try:
                data=self.nv12_staging.read_mapped(copy=False)
                frame=bytes(data[:self.nv12_size])
            finally:
                self.nv12_staging.unmap()
            self._evict()
            if not active:
                self._empty_nv12=frame
            return frame
        enc.copy_texture_to_buffer({"texture":self.target},
            {"buffer":self.staging,"offset":0,"bytes_per_row":self.row_stride,
             "rows_per_image":self.height},(self.width,self.height,1))
        self.device.queue.submit([enc.finish()])
        # Read only the completed GPU image. Construct the packed RGB Pillow
        # result while mapped; unmap cannot invalidate the converted copy.
        self.staging.map_sync(self.wgpu.MapMode.READ)
        try:
            data=self.staging.read_mapped(copy=False)
            frame=Image.frombuffer("RGBA",(self.width,self.height),data,
                "raw","RGBA",self.row_stride,1).convert("RGB")
        finally:
            self.staging.unmap()
        self._evict()
        if not active:
            self._empty_frame=frame.copy()
        return frame

    def close(self):
        if self._closed:
            return
        self._closed=True
        for item in self._cache.values():
            try: item[0].destroy()
            except Exception: pass
        self._cache.clear()
        for resource in (*self._fixed,self.target,self.vertex_buffer,self.staging,self.nv12_storage,self.nv12_staging,self.device):
            if resource is not None:
                try: resource.destroy()
                except Exception: pass
        self._fixed.clear()
