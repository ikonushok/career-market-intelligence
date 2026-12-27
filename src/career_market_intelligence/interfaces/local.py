"""Read one immutable import and write its local evidence to a new private file."""
from contextlib import closing
from hashlib import sha256
import json
import os
import sqlite3
from tempfile import NamedTemporaryFile

from ..domain.models import AnalysisRun, Vacancy
from ..extraction.core import ExtractionError
from ..extraction.local import LocalExtractor


def snapshot(db, run_id, limit):
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute('SELECT report_json FROM analysis_runs WHERE run_id=?', (run_id,)).fetchone()
        if not row:
            raise ExtractionError('import_run_not_found')
        run = AnalysisRun.model_validate_json(row[0])
        if run.mode not in ('authorized_import', 'authorized_pdf_import') or run.run_id != run_id:
            raise ExtractionError('unsupported_import')
        if not run.snapshot_refs or len(run.snapshot_refs) > limit:
            raise ExtractionError('empty_or_over_limit_snapshot')
        seen = set()
        for ref in run.snapshot_refs:
            row = conn.execute(
                'SELECT vacancy_json FROM vacancy_versions WHERE canonical_id=? AND version=?',
                (ref.canonical_id, ref.version),
            ).fetchone()
            if not row:
                raise ExtractionError('snapshot_version_missing')
            v = Vacancy.model_validate_json(row[0])
            if (v.canonical_id != ref.canonical_id or v.version != ref.version
                    or v.source != run.source or v.canonical_id in seen):
                raise ExtractionError('invalid_snapshot')
            seen.add(v.canonical_id)
            yield v


def extract(args):
    if args.output.exists() or args.output.is_symlink():
        raise ExtractionError('output_already_exists')
    records = list(snapshot(args.db, args.run_id, args.limit))
    try:
        model = LocalExtractor(args.bundle)
        identity = sha256((args.bundle / 'manifest.json').read_bytes()).hexdigest()
        results = model.predict(records)
    except ImportError:
        raise ExtractionError('local_inference_dependencies_missing') from None
    except Exception:
        raise ExtractionError('invalid_bundle_or_inference_failure') from None

    # Atomic publication without overwriting an existing file, including a racing writer.
    with NamedTemporaryFile(mode='w', dir=args.output.parent, encoding='utf-8') as stream:
        for v in records:
            row = dict(canonical_id=v.canonical_id, version=v.version, content_hash=v.content_hash,
                       model=identity, **results[v.canonical_id])
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, args.output)
    return dict(processed=len(records), roles=model.roles, model=identity)
