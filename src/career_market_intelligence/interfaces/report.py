"""Local human-readable profile output; never renders or fetches external resources."""
from html import escape
import json


def render_profile(report: dict, format: str) -> str:
    if format == "json":
        return json.dumps(report, ensure_ascii=False, indent=2)
    # Only use structured derived fields; never interpolate raw documents.
    sections = [("Competence evidence", report["gap_results"], ("skill_id", "status", "count", "required_count", "rationale")),
                ("Vacancy review", report["matches"], ("title", "canonical_id", "vacancy_version", "disposition", "lexical_score")),
                ("Development actions", report["tasks"], ("priority", "skill_id", "kind", "learning_action", "completion_criterion"))]
    meta = (f"Experimental private result • market N={report['market_denominator']} • "
            f"profile v{report['profile_version']} • as of {report['as_of']}")
    # Include the exact structured evidence for traceability in both formats.
    details = json.dumps(report, ensure_ascii=False, indent=2)
    if format == "markdown":
        def cell(x):
            return "".join(f"&#{ord(c)};" if c in "&<>|[]()!`*#_~\\" else " " if c in "\r\n" else c for c in str(x))
        parts = ["# Career Market Intelligence", meta, "Not a probability of an offer. Unknown is not a confirmed gap."]
        for title, items, columns in sections:
            parts.append("## " + title)
            table = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
            table += ["| " + " | ".join(cell(row[k]) for k in columns) + " |" for row in items]
            parts.append("\n".join(table))
        # Indented code avoids closing a fenced block with untrusted text.
        parts += ["## Structured evidence", "\n".join("    " + line for line in details.splitlines())]
        return "\n\n".join(parts)
    if format != "html":
        raise ValueError("unsupported_report_format")
    parts = ["""<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><meta name="viewport" content="width=device-width"><title>CMI private report</title>""",
             '<style>body{font:16px system-ui;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#18323c}table{border-collapse:collapse;width:100%;margin-bottom:2rem}th,td{padding:.6rem;border-bottom:1px solid #ccd5da;text-align:left;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}h2{margin-top:2rem}</style>',
             '<h1>Career Market Intelligence</h1><p>'+escape(meta)+'</p><p>Not a probability of an offer. Unknown is not a confirmed gap.</p>']
    for title, items, columns in sections:
        parts.append('<h2>'+escape(title)+'</h2><table><thead><tr>'+''.join('<th>'+escape(k)+'</th>' for k in columns)+'</tr></thead><tbody>')
        parts.extend('<tr>'+''.join('<td>'+escape(str(row[k]))+'</td>' for k in columns)+'</tr>' for row in items)
        parts.append('</tbody></table>')
    parts.append('<details><summary>Structured evidence</summary><pre>'+escape(details)+'</pre></details></html>')
    return '\n'.join(parts)
