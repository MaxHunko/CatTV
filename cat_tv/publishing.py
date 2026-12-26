"""Local, deterministic publication packs for CatTVOnTheWall.

No upload or API calls. The cover uses the project's approved avatar, bundled
OFL font, real sprite frames and the selected scene's licensed texture.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps, ImageColor

from .engine import _assets, _relative, validate_settings, EngineError

WIDTH, HEIGHT = 1280, 720
MAX_JPG_BYTES = 2_000_000
MAX_TITLE = 100
MAX_DESCRIPTION_BYTES = 5000
MAX_TAG_CHARS = 500
HANDLE = "@CatTVOnTheWall"
CHANNEL_URL = "https://www.youtube.com/@CatTVOnTheWall"
MARKER = "CatTVWall"
HASHTAGS = ["#CatTVWall", "#CatTVOnTheWall"]
PALETTES = {
    "cyan": {"background_color": "#59CFF1", "text_color": "#073DB6", "accent_color": "#B9F01A"},
    "lime": {"background_color": "#C6F35D", "text_color": "#073DB6", "accent_color": "#60CDEE"},
    "blue": {"background_color": "#0A4BC4", "text_color": "#FFFFFF", "accent_color": "#B9F01A"},
}
NAMES = {
    "black_rat": ("Rat", "Щур", "Крыса"),
    "pigeon": ("Pigeon", "Голуб", "Голубь"),
    "honey_bee": ("Bee", "Бджола", "Пчела"),
}
SCENE_NAMES = {
    "forest_floor": ("forest path", "лісова стежка", "лесная тропа"),
    "forest_ground": ("forest floor", "лісова підстилка", "лесная подстилка"),
    "ground_grey": ("stone path", "кам'яна стежка", "каменная тропа"),
    "sand_01": ("sandy ground", "піщана поверхня", "песчаная поверхность"),
    "wooden_planks": ("wooden boards", "дерев'яний настил", "деревянный настил"),
}
LANGS = {"en": 0, "uk": 1, "ru": 2}


def _safe_text(value, default="", limit=500):
    if value is None:
        return default
    if not isinstance(value, str):
        raise EngineError("Publication text must be a string.")
    # YouTube rejects angle-brackets and control characters in metadata.
    value = re.sub(r"[^\S\n]+", " ", value.replace("\r\n", "\n").replace("\r", "\n"))
    value = "".join(c for c in value if c == "\n" or (ord(c) >= 32 and c not in "<>"))
    return value.strip()[:limit]


def _utf8_limit(value, max_bytes):
    if len(value.encode("utf-8")) <= max_bytes:
        return value
    return value.encode("utf-8")[:max(0,max_bytes)].decode("utf-8", "ignore").rstrip()


def _language(value):
    value = "uk" if value == "ua" else value or "en"
    if value not in LANGS:
        raise EngineError("Publication language: choose en, uk or ru.")
    return value


def _episode(value):
    if value is None or value == "":
        return 1
    if isinstance(value, bool):
        raise EngineError("Episode must be a positive integer.")
    try:
        number = int(str(value))
    except (TypeError,ValueError):
        raise EngineError("Episode must be a positive integer.") from None
    if not 1 <= number <= 999999:
        raise EngineError("Episode must be in 1-999999.")
    return number


def _color(value):
    if not isinstance(value,str) or re.fullmatch(r"#[0-9a-fA-F]{6}",value) is None:
        raise EngineError("Choose a color in #RRGGBB format.")
    return value.upper()


def _name(ident,language):
    names=NAMES.get(ident)
    return names[LANGS[language]] if names else ident.replace("_"," ").title()


def _join_names(ids,language):
    values=[_name(i,language) for i in ids]
    conj=(" & " if language=="en" else " і " if language=="uk" else " и ")
    if len(values)>1:
        return ", ".join(values[:-1])+conj+values[-1]
    return values[0]


def _duration(seconds,language):
    sec=int(round(seconds))
    h,rem=divmod(sec,3600);m,sec=divmod(rem,60)
    units={"en":("h","min","s"),"uk":("год","хв","с"),"ru":("ч","мин","с")}[language]
    return " ".join(f"{v} {u}" for v,u in zip((h,m,sec),units) if v) or f"0 {units[2]}"


def _tag_count(tags):
    # YouTube counts separators and quotes around multi-word tags, not merely
    # the visually displayed comma-separated tag text.
    return sum(len(t)+(2 if " " in t else 0) for t in tags)+max(0,len(tags)-1)


def _tags(values):
    if isinstance(values,str):
        values=values.replace("\n",",").split(",")
    if not isinstance(values,(list,tuple)):
        raise EngineError("Tags must be a list or comma-separated text.")
    tags=[];seen=set()
    for value in values[:160]:
        if not isinstance(value,str):
            continue
        tag=" ".join(_safe_text(value,limit=120).split()).strip(' ,"#')
        key=tag.casefold()
        if not tag or key in seen:
            continue
        if _tag_count(tags+[tag])>MAX_TAG_CHARS:
            continue
        tags.append(tag);seen.add(key)
    return tags


def _default_tags(cfg,language):
    common=["CatTVWall","CatTVOnTheWall","cat tv","videos for cats",
            "cat videos to watch","cat entertainment","cat tv for cats to watch",
            "cat enrichment videos","cat tv projector","projector for cats",
            "cat tv on television","cat stimulation video","cats watching tv",
            "cat hunting video","cat chase video","animated prey",
            f"cat tv {cfg['fps']} fps"]
    additions={
        "black_rat":["rat video for cats","mouse video for cats","mice for cats to watch","virtual prey"],
        "pigeon":["bird video for cats","pigeon video","birds for cats to watch","bird watching for cats"],
        "honey_bee":["bee video for cats","insects for cats to watch","buzzing bee"],
    }
    for ident in cfg["prey_ids"]:
        common+=additions.get(ident,[_name(ident,"en").lower()+" for cats"])
    common += {"en":[],"uk":["відео для котів","котяче тв","ігри для котів"],
               "ru":["видео для кошек","кошачье тв","игры для котов"]}[language]
    return _tags(common)


def _credits(root,cfg):
    out=[]
    def add(kind,ident,meta):
        credit={"kind":kind,"id":ident}
        for key in ("title","author","license","license_id","license_url",
                    "source_url","source","modifications","attribution","attribution_text"):
            if key in meta:
                credit[key]=meta[key]
        if "source_url" not in credit and isinstance(meta.get("source"),str):
            credit["source_url"]=meta["source"]
        out.append(credit)
    catalog=_assets(root,"prey")
    for ident in cfg["prey_ids"]:
        add("prey",ident,catalog[ident][1])
    scene=_assets(root,"scenes")[cfg["scene_id"]][1]
    add("scene",cfg["scene_id"],scene)
    if cfg.get("sound_enabled") and cfg.get("sound_volume",0)>0:
        from .audio import audio_provenance
        for item in audio_provenance(root,cfg).get("sources",[]):
            add("audio",str(item.get("id","recording")),item)
    return out


def _credit_lines(credits):
    lines=[]
    for item in credits:
        name=item.get("title") or item["id"]
        author=item.get("author","Unknown author")
        if isinstance(author,list):
            author=", ".join(str(a) for a in author)
        lic=item.get("license") or item.get("license_id") or "License in asset record"
        source=item.get("source_url","")
        url=item.get("license_url","")
        # All active assets are credited individually. Include license links
        # for attribution licenses, the original source, and modifications.
        change=item.get("modifications") or {
            "prey":"rendered as animated sprites",
            "scene":"cropped/background composition",
            "audio":"edited excerpts; gain, fade and stereo panning",
        }.get(item["kind"],"adapted")
        if isinstance(change,list):
            change="; ".join(map(str,change))
        line=f"{name} — {author} ({lic}); {change}."
        if source: line+=f" {source}"
        if url and url!=source: line+=f" | {url}"
        lines.append(line)
    return lines


def _normalized_options(root,cfg,options):
    if options is None: options={}
    if not isinstance(options,dict): raise EngineError("Publication settings must be an object.")
    language=_language(options.get("language"))
    episode=_episode(options.get("episode_number",options.get("episode")))
    selected=options.get("cover_prey_ids",options.get("prey_ids"))
    if selected is None or selected==[]:
        selected=cfg["prey_ids"]
    if not isinstance(selected,(list,tuple)):
        raise EngineError("Cover prey must be a list.")
    cover=[]
    for ident in selected:
        if ident not in cfg["prey_ids"]:
            raise EngineError("Cover may only show prey selected for this video.")
        if ident not in cover: cover.append(ident)
    if not cover: cover=list(cfg["prey_ids"])
    if len(cover)>3:
        # The thumbnail has three visual slots, not an unreadable wall of icons.
        cover=cover[:3]
    palette=options.get("accent_preset",options.get("palette","cyan")) or "cyan"
    if palette in ("brand","classic","default","custom"):
        palette="cyan"
    if palette not in PALETTES: raise EngineError("Unknown thumbnail palette.")
    colors={k:_color(options[k]) if options.get(k) else v for k,v in PALETTES[palette].items()}
    names=_join_names(cover,language)
    cat_tv={"en":"HUNT TIME","uk":"ПОЛЮВАННЯ","ru":"ВРЕМЯ ОХОТЫ"}[language]
    head=options.get("thumbnail_title")
    if not head or not str(head).strip(): head=cat_tv+"\n"+names.upper()
    head=_safe_text(head,limit=100)
    sub=options.get("thumbnail_subtitle",options.get("thumbnail_kicker"))
    if sub is None:
        pace={"calm":("CALM","СПОКІЙНО","СПОКОЙНО"),"balanced":("BALANCED","ПОМІРНО","УМЕРЕННО"),
              "lively":("LIVELY","АКТИВНО","АКТИВНО")}[cfg["activity"]][LANGS[language]]
        cap={"en":"MAX","uk":"ДО","ru":"ДО"}[language]
        sub=f"{_duration(cfg['duration_seconds'],language).upper()} • {pace} • {cap} {cfg['prey_count']}"
    sub=_safe_text(sub,limit=75)
    return {"language":language,"episode_number":episode,"episode":episode,
            "series_number":f"{episode:03d}","cover_prey_ids":cover,
            "thumbnail_title":head,"thumbnail_subtitle":sub,"thumbnail_kicker":sub,
            "palette":palette,"accent_preset":palette,**colors}


def _description(cfg,opts,names,scene):
    lang=opts["language"]
    if lang=="en":
        plural={"black_rat":"rats","pigeon":"pigeons","honey_bee":"bees"}
        animals=[plural.get(ident,_name(ident,"en").lower()) for ident in cfg["prey_ids"]]
        if len(animals)==1: subjects=animals[0]
        elif len(animals)==2: subjects=" and ".join(animals)
        else: subjects=", ".join(animals[:-1])+" and "+animals[-1]
        return (f"Cat TV for cats to watch on a television, monitor or projector! Watch animated {subjects} move across {scene}, with natural changes of speed, pauses and off-screen entrances/exits."
                "\n\nLet your cat approach freely and supervise the session. Secure the screen or projector, stop if your cat seems distressed, and offer physical play with a catchable toy. This is animated screen entertainment, not a replacement for real play or a proven therapeutic effect.")
    if lang=="uk":
        return (f"Відео для котів на телевізорі, моніторі або проєкторі. Спостерігайте за анімованою здобиччю ({names}), яка рухається природним фоном: {scene}, зупиняється й виходить за межі кадру."
                "\n\nДозвольте коту дивитися добровільно, наглядайте за ним і закріпіть екран. Припиніть сеанс за ознак дискомфорту й запропонуйте справжню гру з іграшкою, яку можна впіймати. Це екранна розвага, а не лікування чи заміна справжньої гри.")
    return (f"Видео для кошек на телевизоре, мониторе или проекторе. Наблюдайте за анимированной добычей ({names}), которая движется на естественном фоне: {scene}, останавливается и выходит за пределы кадра."
            "\n\nПусть кошка смотрит добровольно; присматривайте за ней и надёжно закрепите экран. Прекратите сеанс при признаках дискомфорта и предложите настоящую игру с игрушкой, которую можно поймать. Это экранное развлечение, а не лечение или замена настоящей игры.")


_SPECIES_HASHTAGS={"black_rat":"#RatVideoForCats","pigeon":"#BirdVideoForCats","honey_bee":"#BeeVideoForCats"}
_PUBLIC_TITLES={"black_rat":"Black Rat (Free download)","honey_bee":"Animated Bee","pigeon":"Pigeon"}


def _public_hashtags(cfg):
    return [*HASHTAGS,"#CatTV","#VideosForCats",*(_SPECIES_HASHTAGS[i] for i in cfg["prey_ids"] if i in _SPECIES_HASHTAGS)]


def _requires_attribution(item):
    # CC0/public domain do not impose attribution. Unknown or custom licenses
    # remain credited conservatively; all records are kept in the local pack.
    lic=str(item.get("license_id") or item.get("license") or "").casefold()
    compact=re.sub(r"[^a-z0-9]","",lic)
    return not ("cc0" in compact or "publicdomain" in compact or compact in {"pd","cczero"})


def _public_credit_lines(credits):
    lines=[]
    for item in credits:
        if not _requires_attribution(item): continue
        if item["kind"]=="prey" and item["id"] in _PUBLIC_TITLES:
            title=_PUBLIC_TITLES[item["id"]]
            author=item.get("author","Unknown author")
            if item["id"]=="honey_bee": author+=" (ne0ns)"
            line=f"{title} — {author}. Adapted into transparent animated 2D sprites."
            if item.get("source_url"): line+=" "+item["source_url"]
            if item["id"]=="pigeon": line+=" Underlying Pigeon #1: https://skfb.ly/oQsJv ; prior adaptation by SuperactiveGames."
            line+=" CC BY 4.0: https://creativecommons.org/licenses/by/4.0/"
            lines.append(line)
        else: lines.extend(_credit_lines([item]))
    return lines

def build_publication(root,settings,options=None):
    """Create/edit metadata with reproducible settings and mandatory credits."""
    root=Path(root);cfg=validate_settings(settings,root);options=options or {}
    opts=_normalized_options(root,cfg,options)
    lang=opts["language"]
    names=_join_names(cfg["prey_ids"],lang)
    scene=SCENE_NAMES.get(cfg["scene_id"],(cfg["scene_id"],)*3)[LANGS[lang]]
    default_title={
        "en":f"{names} Cat TV",
        "uk":f"{names}: відео для котів",
        "ru":f"{names}: видео для кошек",
    }[lang]
    title=_safe_text(options.get("title"),default_title,300) or default_title
    # Preserve the series marker and avoid cutting a word in the default
    # or user-supplied title when it exceeds YouTube's 100-character cap.
    title=re.sub(r"\s*[|·•\-]?\s*CatTVWall(?:\s*#\d+)?\s*$","",title,flags=re.I).rstrip()
    suffix=f" | {MARKER} #{opts['series_number']}"
    title=" ".join(title.split())
    avail=MAX_TITLE-len(suffix)
    if len(title)>avail:
        cut=title[:avail]
        if " " in cut and len(title)>avail and title[avail]!=" ":
            cut=cut.rsplit(" ",1)[0]
        title=cut.rstrip(" |·•,-")
    title=title+suffix
    credits=_credits(root,cfg)
    body=_safe_text(options.get("description"),limit=12000) or _description(cfg,opts,names,scene)
    # Remove generated lines only. Manual edits outside the auto footer are
    # preserved, including user-written paragraphs and custom hashtags.
    public_lines=_public_credit_lines(credits)
    hashtags=_public_hashtags(cfg)
    generated_lines=set(_credit_lines(credits)+public_lines)
    channel_lines={CHANNEL_URL.casefold(), ("Channel: "+CHANNEL_URL).casefold()}
    auto_tags=set([*HASHTAGS,"#CatTV","#VideosForCats",*_SPECIES_HASHTAGS.values()])
    tag_rx=re.compile(r"(?<!\w)(?:"+"|".join(re.escape(tag) for tag in sorted(auto_tags,key=len,reverse=True))+r")\b",re.I)
    cleaned=[]
    for line in body.splitlines():
        stripped=line.strip()
        if stripped.casefold() in channel_lines or stripped=="Asset credits:" or stripped in generated_lines:
            continue
        if stripped.startswith("#"):
            line=tag_rx.sub("",line).strip()
        if tag_rx.search(line):
            line=tag_rx.sub("",line).rstrip()
        cleaned.append(line)
    body=re.sub(r"\n{3,}","\n\n","\n".join(cleaned)).strip()
    attribution=("\n\nAsset credits:\n"+"\n".join(public_lines)) if public_lines else ""
    footer=attribution+f"\n\nChannel: {CHANNEL_URL}\n{' '.join(hashtags)}"
    budget=MAX_DESCRIPTION_BYTES-len(footer.encode("utf-8"))
    if budget<0: raise EngineError("Asset credits exceed the YouTube description limit.")
    description=_utf8_limit(body,budget)+footer
    tags=_tags(options["tags"]) if "tags" in options and options["tags"] is not None else _default_tags(cfg,lang)
    return {**opts,"title":title,"description":description,"tags":tags,
            "tags_csv":", ".join(tags),"tags_count":_tag_count(tags),
            "description_bytes":len(description.encode("utf-8")),"hashtags":hashtags,
            "handle":HANDLE,"channel_url":CHANNEL_URL,"credits":credits,
            "video_settings":cfg}


def _font(root,size,weight=900):
    size=max(12,int(size))
    bundled=Path(root)/"assets"/"brand"/"Nunito-wght.ttf"
    if bundled.is_file():
        font=ImageFont.truetype(str(bundled),size)
        try: font.set_variation_by_axes([int(weight)])
        except (OSError,AttributeError,ValueError): pass
        return font
    # Unit tests or a source-only installation may not include brand files.
    # Fonts use a genuine Cyrillic-capable system fallback, not tofu.
    for path in ("C:/Windows/Fonts/segoeuib.ttf","C:/Windows/Fonts/arialbd.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if Path(path).is_file():
            return ImageFont.truetype(path,size)
    return ImageFont.load_default(size=size)


def _measure(draw,text,font):
    x0,y0,x1,y1=draw.textbbox((0,0),text,font=font)
    return (x1-x0,y1-y0)


def _put(draw,xy,text,font,fill,stroke_width=0,stroke_fill=None):
    # Place the actual ink at the requested top-left, independent of ascent.
    bbox=draw.textbbox((0,0),text,font=font,stroke_width=stroke_width)
    draw.text((xy[0]-bbox[0],xy[1]-bbox[1]),text,font=font,fill=fill,
              stroke_width=stroke_width,stroke_fill=stroke_fill)


def _fit_font(root,draw,text,width,start=90,min_size=25,weight=1000):
    for size in range(start,min_size-1,-2):
        font=_font(root,size,weight)
        if _measure(draw,text,font)[0]<=width:
            return font
    return _font(root,min_size,weight)


def _wrap(draw,text,font,width):
    lines=[]
    for paragraph in text.splitlines():
        words=paragraph.split()
        if not words: continue
        line=""
        for word in words:
            if _measure(draw,word,font)[0]>width:
                if line: lines.append(line);line=""
                chunk=""
                for ch in word:
                    if chunk and _measure(draw,chunk+ch,font)[0]>width:
                        lines.append(chunk);chunk=ch
                    else: chunk+=ch
                line=chunk
            elif not line:
                line=word
            elif _measure(draw,line+" "+word,font)[0]<=width:
                line+=" "+word
            else:
                lines.append(line);line=word
        if line: lines.append(line)
    return lines or ["CAT TV"]


def _headline(root,canvas,opts):
    draw=ImageDraw.Draw(canvas)
    text=opts["thumbnail_title"].strip().upper()
    max_width=565
    max_height=340
    paragraphs=[line.strip() for line in text.splitlines() if line.strip()]
    # Each intentional line gets its own fitted weight/size: avoid chopping
    # Cyrillic words in half when the title is a long but ordinary word.
    lines=[]
    if len(paragraphs)>1:
        for line in paragraphs:
            if _measure(draw,line,_font(root,34,1000))[0]<=max_width:
                lines.append(line)
            else:
                lines.extend(_wrap(draw,line,_font(root,42,1000),max_width))
    else:
        for nominal in range(100,36,-3):
            lines=_wrap(draw,paragraphs[0] if paragraphs else "HUNT TIME",
                        _font(root,nominal,1000),max_width)
            if len(lines)<=3:
                break
    lines=lines[:6]
    for size in range(120,32,-4):
        fonts=[_fit_font(root,draw,line,max_width,size if i==0 else round(size*.78),
                         26,1000) for i,line in enumerate(lines)]
        heights=[_measure(draw,line,font)[1] for line,font in zip(lines,fonts)]
        gap=max(7,round(size*.11))
        total=sum(heights)+gap*(len(lines)-1)
        if total<=max_height: break
    top=156+max(0,(max_height-total)//2)
    fill=opts["text_color"]
    for line,font,height in zip(lines,fonts,heights):
        if _measure(draw,line,font)[0]>max_width:
            while line and _measure(draw,line+"…",font)[0]>max_width:
                line=line[:-1]
            line=line.rstrip()+"…"
        _put(draw,(56,top),line,font,fill)
        top+=height+gap


def _blend_color(color,other,t):
    rgb=ImageColor.getrgb(color);b=ImageColor.getrgb(other)
    return tuple(round(x*(1-t)+y*t) for x,y in zip(rgb,b))


def _dark_or_white(color):
    r,g,b=ImageColor.getrgb(color)
    # Good contrast choice for the accents on the supplied palettes.
    return "#073175" if (.2126*r+.7152*g+.0722*b)>140 else "#FFFFFF"


def _rounded_mask(size,radius):
    mask=Image.new("L",size,0)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,size[0]-1,size[1]-1),radius=radius,fill=255)
    return mask


def _avatar(root,size):
    brand=Path(root)/"assets"/"brand"
    paths=[brand/"CatTVOnTheWall-Avatar-Fit.png",brand/"CatTVOnTheWall-Avatar-3D.png"]
    for path in paths:
        if path.is_file():
            with Image.open(path) as src:
                img=ImageOps.fit(src.convert("RGBA"),(size,size),method=Image.Resampling.LANCZOS)
            mask=Image.new("L",(size,size),0);ImageDraw.Draw(mask).ellipse((0,0,size-1,size-1),fill=255)
            img.putalpha(mask)
            return img
    return None


def _cover_sprite(directory,data,seed,index):
    clips=data.get("clips",{})
    # Show recognizable true animation snapshots; don't fabricate species.
    clip=next((c for c in ("run","walk","idle","peck") if clips.get(c)),None)
    if not clip:
        raise EngineError("Selected prey has no thumbnail animation frame.")
    dirs=clips[clip]
    # Horizontal/three-quarter atlas headings best show silhouettes.
    desired=(0,4,1,5)[(seed+index)%4]
    key=str(desired)
    if key not in dirs or not dirs[key]:
        key=next((k for k,v in dirs.items() if v),None)
    if key is None: raise EngineError("Selected prey has no available frames.")
    choices=dirs[key]
    # Sample three authentic frames, choose central silhouette by occupied
    # bounds so a crouched frame does not make the species illegible.
    indices=list(dict.fromkeys([0,len(choices)//3,(2*len(choices))//3]))
    candidates=[]
    for i in indices:
        path=_relative(directory,choices[i])
        with Image.open(path) as src:
            rgba=src.convert("RGBA")
        bounds=rgba.getchannel("A").getbbox()
        if bounds:
            image=rgba.crop(bounds)
            candidates.append((image.width*image.height,i,image))
    if not candidates: raise EngineError("Selected prey thumbnail is empty.")
    return max(candidates,key=lambda x:(x[0],-x[1]))[2]


def _paste_cover_animal(panel,sprite,center,limits,ground=True):
    ratio=min(limits[0]/sprite.width,limits[1]/sprite.height)
    size=(max(1,round(sprite.width*ratio)),max(1,round(sprite.height*ratio)))
    obj=sprite.resize(size,Image.Resampling.LANCZOS)
    x=round(center[0]-obj.width/2);y=round(center[1]-obj.height/2)
    if ground:
        shadow=Image.new("RGBA",panel.size)
        draw=ImageDraw.Draw(shadow)
        sw=max(30,obj.width*.48);sh=max(12,obj.height*.25)
        draw.ellipse((center[0]-sw/2,center[1]+obj.height*.27-sh*.5,
                      center[0]+sw/2,center[1]+obj.height*.27+sh*.5),fill=(9,17,27,65))
        panel.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(9)))
    panel.alpha_composite(obj,(x,y))


def _render_panel(root,cfg,opts):
    # Framed photo texture from the exact video background, with authentic
    # selected 3-D prey sprites composited as an editorial thumbnail montage.
    w,h=554,492
    scene_dir,scene=_assets(root,"scenes")[cfg["scene_id"]]
    with Image.open(_relative(scene_dir,scene.get("background","background.jpg"))) as src:
        panel=ImageOps.fit(src.convert("RGBA"),(w,h),method=Image.Resampling.LANCZOS)
    catalog=_assets(root,"prey")
    items=[]
    for index,ident in enumerate(opts["cover_prey_ids"]):
        directory,data=catalog[ident]
        kind=data.get("behavior_kind","rodent")
        img=_cover_sprite(directory,data,cfg["seed"],index)
        items.append((kind,ident,data,img))
    # Most identifiable first, smaller insect last. User controls which
    # actual species appear; their relative sizes remain intentional.
    order={"rodent":0,"bird":1,"fish":2,"insect":3}
    items.sort(key=lambda x:order.get(x[0],1))
    count=len(items)
    if count==1:
        placements=[((w*.50,h*.51),(w*.86,h*.78))]
    elif count==2:
        placements=[((w*.49,h*.27),(w*.84,h*.40)),
                    ((w*.55,h*.73),(w*.73,h*.40))]
        if items[-1][0]=="insect":
            placements[-1]=((w*.58,h*.74),(w*.42,h*.35))
    else:
        placements=[((w*.50,h*.25),(w*.86,h*.39)),
                    ((w*.66,h*.72),(w*.57,h*.39)),
                    ((w*.21,h*.69),(w*.27,h*.31))]
        if items[-1][0]!="insect":
            placements[-1]=((w*.22,h*.75),(w*.36,h*.29))
    for (kind,ident,data,img),(center,limits) in zip(items,placements):
        ground=data.get("locomotion","ground")!="flight" and kind!="fish"
        _paste_cover_animal(panel,img,center,limits,ground=ground)
    return panel


def render_thumbnail(root,settings,options=None):
    """Return an editable, deterministic, 1280x720 RGB branded thumbnail."""
    root=Path(root);cfg=validate_settings(settings,root)
    opts=_normalized_options(root,cfg,options)
    bg=opts["background_color"];text=opts["text_color"];accent=opts["accent_color"]
    # Subtle brand-colored light gradient; the main cyan/cobalt/lime scheme
    # remains recognizable at 320x180.
    gradient=Image.linear_gradient("L").resize((WIDTH,HEIGHT),Image.Resampling.BILINEAR)
    canvas=ImageOps.colorize(gradient,_blend_color(bg,"#FFFFFF",.055),
                            _blend_color(bg,"#001A5F",.055)).convert("RGBA")
    glow=Image.new("RGBA",(WIDTH,HEIGHT))
    gd=ImageDraw.Draw(glow)
    gd.ellipse((697,-110,1450,670),fill=(255,255,255,38))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(65)))
    # Brand avatar and wordmark. The image is the actual approved artwork,
    # not a recreated mascot or a screenshot of the YouTube page.
    draw=ImageDraw.Draw(canvas)
    avatar=_avatar(root,100)
    if avatar is not None:
        draw.ellipse((50,35,158,143),fill="#FFFFFF")
        canvas.alpha_composite(avatar,(54,39))
        brand_x=172
    else:
        brand_x=56
    brand_font=_fit_font(root,draw,"CAT TV",425,54,36,1000)
    _put(draw,(brand_x,52),"CAT TV",brand_font,text)
    _put(draw,(brand_x,104),"ON THE WALL",_font(root,21,900),text)
    # Right-hand episode panel. Keep all significant content clear of the
    # platform's duration badge at bottom right.
    badge=f"#{opts['series_number']}"
    bf=_font(root,39,1000)
    bw=max(108,_measure(draw,badge,bf)[0]+38)
    bx=WIDTH-52-bw
    draw.rounded_rectangle((bx,43,WIDTH-52,106),radius=30,fill=accent)
    tw,th=_measure(draw,badge,bf)
    _put(draw,(bx+(bw-tw)//2,43+(63-th)//2),badge,bf,_dark_or_white(accent))
    _headline(root,canvas,opts)
    draw=ImageDraw.Draw(canvas)
    if opts["thumbnail_subtitle"]:
        sub=opts["thumbnail_subtitle"].strip().upper()
        sf=_fit_font(root,draw,sub,505,42,23,950)
        sw,sh=_measure(draw,sub,sf)
        if sw>505:
            while sub and _measure(draw,sub+"…",sf)[0]>505: sub=sub[:-1]
            sub=sub.rstrip()+"…";sw,sh=_measure(draw,sub,sf)
        # Accent pill provides useful runtime or a custom short label.
        py=540
        draw.rounded_rectangle((56,py,56+sw+44,py+66),radius=30,fill=accent)
        _put(draw,(78,py+(66-sh)//2),sub,sf,_dark_or_white(accent))
    # Large authentic prey panel, with a soft shadow and rounded light rim.
    panel=_render_panel(root,cfg,opts)
    px,py=672,139
    pw,ph=panel.size
    shadow=Image.new("RGBA",(WIDTH,HEIGHT));sd=ImageDraw.Draw(shadow)
    sd.rounded_rectangle((px-8,py+8,px+pw+9,py+ph+20),radius=55,fill=(3,31,91,88))
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(19)))
    draw=ImageDraw.Draw(canvas)
    draw.rounded_rectangle((px-6,py-6,px+pw+6,py+ph+6),radius=47,fill="#FFFFFF")
    panel.putalpha(_rounded_mask(panel.size,41))
    canvas.alpha_composite(panel,(px,py))
    # Thin accent underlines the channel's cyan/blue/lime identity.
    draw=ImageDraw.Draw(canvas)
    draw.rounded_rectangle((56,646,220,656),radius=5,fill=accent)
    return canvas.convert("RGB")


def _jpg_bytes(image):
    for quality in (94,91,88,84,78,70,60):
        buf=io.BytesIO()
        image.save(buf,format="JPEG",quality=quality,optimize=True,progressive=True,subsampling=1)
        if buf.tell()<MAX_JPG_BYTES:
            return buf.getvalue()
    raise EngineError("Unable to fit thumbnail under 2 MB.")


def _atomic_bytes(path,data):
    path=Path(path)
    with tempfile.NamedTemporaryFile(prefix=".publication-",dir=path.parent,delete=False) as fp:
        temp=Path(fp.name);fp.write(data)
    try:
        os.replace(temp,path)
    finally:
        if temp.exists(): temp.unlink()


def write_publication(root,settings,options,output_dir):
    """Save the thumbnail, metadata and individual copy/paste files.

    Output directory must be the authorized local job directory; replacing
    these named publication files is supported for user edits.
    """
    output_dir=Path(output_dir)
    output_dir.mkdir(parents=True,exist_ok=True)
    metadata=build_publication(root,settings,options)
    thumbnail=render_thumbnail(root,settings,options)
    image_bytes=_jpg_bytes(thumbnail)
    files={
        "thumbnail":output_dir/"thumbnail.jpg",
        "publication":output_dir/"publication.json",
        "title_file":output_dir/"title.txt",
        "description_file":output_dir/"description.txt",
        "tags_file":output_dir/"tags.txt",
        "credits_file":output_dir/"credits.txt",
    }
    data={"thumbnail_width":WIDTH,"thumbnail_height":HEIGHT,"thumbnail_bytes":len(image_bytes),
          **metadata}
    _atomic_bytes(files["thumbnail"],image_bytes)
    _atomic_bytes(files["title_file"],metadata["title"].encode("utf-8"))
    _atomic_bytes(files["description_file"],metadata["description"].encode("utf-8"))
    _atomic_bytes(files["tags_file"],metadata["tags_csv"].encode("utf-8"))
    _atomic_bytes(files["credits_file"],("\n".join(_credit_lines(metadata["credits"]))+"\n").encode("utf-8"))
    _atomic_bytes(files["publication"],json.dumps(data,ensure_ascii=False,indent=2).encode("utf-8"))
    result={k:str(v.resolve()) for k,v in files.items()}
    return {**result,"thumbnail_path":result["thumbnail"],"publication_path":result["publication"],
            "title_path":result["title_file"],"description_path":result["description_file"],
            "tags_path":result["tags_file"],"metadata":data}


__all__=["build_publication","render_thumbnail","write_publication"]

