"""Entry point: python -m cat_tv (UI) or python -m cat_tv render/frame."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

def cli() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] not in {"assets","frame","render","preview","publish"}:
        from .ui import main
        # ui owns localhost command-line flags.
        result = main()
        return int(result or 0)
    from .engine import available_assets, validate_settings, render_frame, render_video
    parser = argparse.ArgumentParser(description="Cat Field Lab — локальная генерация")
    sub = parser.add_subparsers(dest="command",required=True)
    sub.add_parser("assets")
    for name in ("frame","render","preview","publish"):
        p = sub.add_parser(name)
        p.add_argument("--config",type=Path,default=ROOT/"configs"/"standard.json")
        p.add_argument("--out",type=Path,required=True)
        if name in {"render","preview"}:
            p.add_argument("--compute-backend",choices=("auto","gpu","cpu"),help="Override the video compute backend")
        if name in {"render","publish"}:
            p.add_argument("--publication",type=Path,help="Optional JSON publication options")
        if name == "frame":
            p.add_argument("--at",type=float,default=4.0)
        if name == "preview":
            p.add_argument("--seconds",type=float,default=20.)
    args = parser.parse_args(argv)
    try:
        if args.command == "assets":
            print(json.dumps(available_assets(ROOT),ensure_ascii=False,indent=2))
            return 0
        settings = json.loads(args.config.read_text(encoding="utf8"))
        if getattr(args,"compute_backend",None):
            settings["compute_backend"] = args.compute_backend
        if args.command == "preview":
            settings["duration_seconds"] = args.seconds
        settings = validate_settings(settings,ROOT)
        out = args.out.resolve()
        out.parent.mkdir(parents=True,exist_ok=True)
        if args.command=="publish":
            from .publishing import write_publication
            options = json.loads(args.publication.read_text(encoding="utf8")) if args.publication else {}
            print(json.dumps(write_publication(ROOT,settings,options,out),ensure_ascii=False,indent=2,default=str))
        elif args.command=="frame":
            if not 0<=args.at<settings["duration_seconds"]:
                raise ValueError("Время кадра должно быть внутри длительности.")
            render_frame(ROOT,settings,args.at).save(out)
            print(out)
        else:
            if args.command == "render":
                from .publishing import build_publication, write_publication
                options = json.loads(args.publication.read_text(encoding="utf8")) if args.publication else {}
                build_publication(ROOT,settings,options)
            report = render_video(ROOT,settings,out,progress=lambda pct,msg:print(f"{pct:5.1f}% {msg}",flush=True))
            if args.command == "render":
                report["publication"] = write_publication(ROOT,report["settings"],options,out.parent/(out.stem+"-publication"))
            print(json.dumps(report,ensure_ascii=False,indent=2,default=str))
        return 0
    except KeyboardInterrupt:
        print("Отменено.",file=sys.stderr)
        return 130
    except Exception as e:
        print(f"Ошибка: {e}",file=sys.stderr)
        return 1

if __name__=="__main__":
    raise SystemExit(cli())
