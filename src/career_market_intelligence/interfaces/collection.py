"""Explicit CLI commands for the private PDF collection workflow."""
from pathlib import Path

from career_market_intelligence.sources import collection
from career_market_intelligence.sources.collection_policy import CardPolicy


def register(commands, positive):
    corpus = commands.add_parser("corpus", help="check the private market corpus")
    corpus_actions = corpus.add_subparsers(dest="corpus_action", required=True)
    verify = corpus_actions.add_parser("verify")
    verify.add_argument("--data", type=Path, default=Path("data"))
    verify.add_argument("--confirm-authorized", action="store_true", required=True)
    external = corpus_actions.add_parser("import-external", help="accept reviewed local external card PDFs")
    external.add_argument("manifest", type=Path)
    external.add_argument("--permissions", type=Path, required=True)
    external.add_argument("--data", type=Path, default=Path("data"))
    external.add_argument("--limit", type=positive, default=3)
    external.add_argument("--confirm-authorized", action="store_true", required=True)
    external.add_argument("--confirm-selection")
    external.add_argument("--published-from")
    external.add_argument("--published-to")
    mode = external.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    parser = commands.add_parser("collection", help="private resumable PDF collection queue")
    actions = parser.add_subparsers(dest="collection_action", required=True)

    def action(name, help, *, with_run=True):
        p = actions.add_parser(name, help=help)
        if with_run:
            p.add_argument("run", type=Path, help="private collection run directory")
        p.add_argument("--confirm-authorized", action="store_true", required=True,
                       help="confirm authorized local processing; not a site automation permission")
        return p

    finalize = action("finalize", "verify and commit accepted HH cards to the existing market")
    finalize.add_argument("--data", type=Path, default=Path("data"))
    finalize.add_argument("--keep-queue", action="store_true", help="retain the verified queue for a legacy consumer")
    finalize.add_argument("--downloads", type=Path, help="preview copies here after archive (default ~/Downloads)")
    downloads = action("ingest-downloads", "move named PDFs for active IDs to the private cards folder")
    downloads.add_argument("--downloads", type=Path, required=True)
    downloads.add_argument("--file", type=Path, action="append", required=True, help="PDF basename, repeatable")
    archive = action("archive", "migrate one completed HH queue to verified private history")
    pending = action("deferred", "list archived cards awaiting a role-specific review", with_run=False)
    pending.add_argument("--role")
    pending.add_argument("--limit", type=positive, default=3)
    reuse = action("reuse", "activate selected deferred cards in a managed HH queue")
    reuse.add_argument("--role", required=True)
    reuse.add_argument("--id", action="append", required=True)
    cleanup = action("cleanup-downloads", "verify explicitly named duplicate PDFs", with_run=False)
    cleanup.add_argument("--downloads", type=Path, required=True)
    selection = cleanup.add_mutually_exclusive_group(required=True)
    selection.add_argument("--match", nargs=2, metavar=("NAME", "SHA256"), action="append")
    selection.add_argument("--history", help="preview copies for one archived queue name")
    cleanup.add_argument("--selection", help="exact preview fingerprint, mandatory for --history --apply")
    for command in (archive, pending, reuse, cleanup):
        command.add_argument("--data", type=Path, default=Path("data"))
    for command in (finalize, downloads, archive, reuse, cleanup):
        command.add_argument("--limit", type=positive, default=3)
        mode = command.add_mutually_exclusive_group(required=True)
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--dry-run", action="store_true")

    init = action("init", "create a new private run (never overwrite)")
    init.add_argument("--managed", action="store_true", help="use RUN as a name under DATA/collections/active")
    init.add_argument("--data", type=Path, default=Path("data"))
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
    if args.command == "corpus":
        if args.corpus_action == "import-external":
            from ..sources.external_import import import_external
            return import_external(args.manifest, args.permissions, args.data, args.limit, args.apply,
                                   args.confirm_selection, args.published_from, args.published_to)
        from ..storage.corpus import verify
        return verify(args.data)
    name = args.collection_action
    if name == "deferred":
        from ..sources.deferred import deferred
        return deferred(args.data, args.role, args.limit)
    if name == "cleanup-downloads":
        from ..sources.deferred import cleanup_downloads, history_downloads
        if args.history is not None:
            return history_downloads(args.data, args.downloads, args.history, args.limit, args.apply, args.selection)
        if args.selection is not None:
            from ..sources.adapters import SourceError
            raise SourceError("selection_requires_history")
        return cleanup_downloads(args.data, args.downloads, args.match, args.limit, args.apply)
    root = args.run
    if name == "archive":
        from ..sources.collection_archive import archive
        return archive(root, args.data, args.limit, args.apply)
    if name == "reuse":
        from ..sources.deferred import reuse
        return reuse(root, args.data, args.role, args.id, args.limit, args.apply)
    if name == "finalize":
        from ..sources.finalize import finalize
        return finalize(root, args.data, args.limit, args.apply, auto_archive=not args.keep_queue,
                        downloads=args.downloads or Path.home() / "Downloads")
    if name == "ingest-downloads":
        from ..sources.transfers import downloads
        return downloads(root, args.downloads, args.file, args.limit, args.apply)
    if name == "init":
        if args.managed:
            from ..sources.collection_archive import managed
            root = managed(args.data, root)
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
