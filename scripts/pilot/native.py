"""Entry point for PyInstaller. No shell, browser or updater in worker mode."""
import json
from pathlib import Path
import sys


def main():
    if "--cmi-pdf-worker" in sys.argv:
        from career_market_intelligence.sources.pdf_reader import MAX_BYTES, _worker
        result = _worker(sys.stdin.buffer.read(MAX_BYTES+1), registry="--registry" in sys.argv,
                         legacy_layout="--legacy-layout" in sys.argv)
        print(json.dumps(result,ensure_ascii=True))
        return 0
    from career_market_intelligence.interfaces import pilot
    from career_market_intelligence.analytics import snapshot
    from career_market_intelligence.interfaces.release_assets import install
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--check",action="store_true")
    parser.add_argument("--no-browser",action="store_true")
    parser.add_argument("--download-market",action="store_true")
    parser.add_argument("--download-model",action="store_true")
    parser.add_argument("--bundle",type=Path)
    parser.add_argument("--market",type=Path)
    args = parser.parse_args()
    cache = Path.home()/".cmi"/"assets"
    adjacent = Path(sys.executable).parent/"CMI-Q5.2.zip"
    if not args.bundle and not args.download_model and adjacent.is_file():
        args.bundle = install("model",cache,local=adjacent)
    if args.download_model:
        args.bundle = install("model",cache)
    if args.download_market:
        args.market = install("market",cache)
    if args.check:
        loaded = None
        if snapshot.DATA.exists():
            loaded = snapshot.read_market()
            links = pilot.read_links(snapshot.DATA.parent / pilot.FILENAME, loaded)
            if links:
                print("Links OK", len(links))
            counts = pilot.role_counts(loaded)
            for role, count in counts.items():
                if pilot.market_summary(loaded, role)["count"] != count:
                    raise RuntimeError("Snapshot failed")
            print("Market OK",len(loaded[0].rows),len(counts))
        provider = pilot.BundleProvider(args.bundle) if args.bundle else pilot.rules(loaded)
        pilot.server(provider, loaded).server_close()
        if args.bundle:
            print("Model OK",len(provider.rubric.roles))
        print("CMI OK")
        return 0
    return pilot.serve(args.bundle,args.no_browser,args.market)


if __name__=="__main__":
    sys.exit(main())
