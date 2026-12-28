"""Explicit CLI commands for the private PDF collection workflow."""
from pathlib import Path

from career_market_intelligence.sources import collection
from career_market_intelligence.sources.collection_policy import CardPolicy


def register(commands, positive):
    parser = commands.add_parser("collection", help="private resumable PDF collection queue")
    actions = parser.add_subparsers(dest="collection_action", required=True)

    def action(name, help):
        p = actions.add_parser(name, help=help)
        p.add_argument("run", type=Path, help="private collection run directory")
        p.add_argument("--confirm-authorized", action="store_true", required=True,
                       help="confirm authorized local processing; not a site automation permission")
        return p

    init = action("init", "create a new private run (never overwrite)")
    init.add_argument("--scope", required=True, help="search criteria, date and geography")
    init.add_argument("--origin", default="https://hh.ru", help="exact approved origin; HH is manual-only")
    init.add_argument("--card-prefix", default="/vacancy/")
    init.add_argument("--exclude-registry", type=Path, action="append", default=[])
    init.add_argument("--exclude-reviewed", type=Path, action="append", default=[])
    init.add_argument("--exclude-reason", action="append", default=[], help="exact still-applicable recorded exclusion reason")
    add = action("add-search", "extract direct URLs from selected PDF or flat PDF directory")
    add.add_argument("input", type=Path)
    add.add_argument("--limit", type=positive, default=3)
    action("status", "show persisted aggregate progress")
    preview = action("batch", "preview next batch or resume active URLs")
    preview.add_argument("--size", type=positive, default=15)
    html = action("html", "export a read-only private HTML queue snapshot (no browser launch)")
    html.add_argument("--size", type=positive, default=15)
    html.add_argument("--output", required=True, help="new queue-N.html filename inside run")
    html.add_argument("--compact", action="store_true", help="numbered links, collapsed remaining and processed IDs")
    start = action("start", "activate only the explicitly confirmed preview")
    start.add_argument("--size", type=positive, default=15)
    start.add_argument("--confirm-batch", required=True)
    start.add_argument("--open-chrome", action="store_true", help="dispatch to normal Chrome; unavailable for HH")
    start.add_argument("--confirm-browser-authorized", action="store_true", help="attest source permission for automated opening")
    scan = action("scan", "check all staged card PDFs and show files requiring review")
    scan.add_argument("--limit", type=positive, default=3)
    scan.add_argument("--review-out", help="new review-N.csv inside run, prefilled IDs and SHA; human fills title and true")
    accept = action("accept", "confirm a complete, matched PDF by exact reviewed SHA-256")
    accept.add_argument("id")
    accept.add_argument("--sha256", required=True)
    accept.add_argument("--title", required=True)
    accept.add_argument("--confirm-complete", action="store_true", required=True)
    accept.add_argument("--limit", type=positive, default=3)
    multi = action("accept-batch", "confirm reviewed CSV rows atomically with one full scan")
    multi.add_argument("review_file", type=Path, help="id,sha256,title,complete_description CSV")
    multi.add_argument("--confirm-complete", action="store_true", required=True)
    multi.add_argument("--limit", type=positive, default=3)
    for name in ("retry", "exclude"):
        decision = action(name, "return active ID to queue" if name == "retry" else "record explicit current-scope exclusion")
        decision.add_argument("id")
        decision.add_argument("--reason", required=True)
    export = action("export", "create new manifest or finalized history, no import")
    export.add_argument("--limit", type=positive, default=3)
    export.add_argument("--format", choices=("manifest", "registry", "exclusions"), default="manifest")


def run(args):
    name = args.collection_action
    root = args.run
    if name == "init":
        return collection.create_run(root, CardPolicy(args.origin, args.card_prefix), args.scope,
                                     args.exclude_registry, args.exclude_reviewed, args.exclude_reason)
    if name == "add-search":
        return collection.add_search(root, args.input, args.limit)
    if name == "status":
        return collection.status(root)
    if name == "batch":
        return collection.batch(root, args.size)
    if name == "html":
        return collection.export_html(root, args.size, args.output, compact=args.compact)
    if name == "start":
        return collection.start(root, args.size, args.confirm_batch, open_browser=args.open_chrome,
                                confirm_browser_authorized=args.confirm_browser_authorized)
    if name == "scan":
        return collection.scan(root, args.limit, args.review_out)
    if name == "accept":
        return collection.accept(root, args.id, args.sha256, args.title, args.limit)
    if name == "accept-batch":
        return collection.accept_many(root, collection.reviewed_cards(args.review_file), args.limit)
    if name in {"retry", "exclude"}:
        return collection.decide(root, args.id, name, args.reason)
    return collection.export_manifest(root, args.limit, args.format)
