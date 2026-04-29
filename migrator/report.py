"""
migrator/report.py
------------------
HTML report generation for the Drupal → Liferay migration tool.

Produces a self-contained single-file HTML report (inline CSS, no external
dependencies) summarising the outcome of a full migration run.  The report
contains:

* A summary table with one row per entity type showing total, success, fail,
  and skipped counts plus elapsed time.
* A per-entity-type failures section listing each failed source ID and its
  error message.
* A run metadata header (timestamp, dry-run flag, config source).

No third-party libraries are used — the HTML is built with string formatting.
"""

from __future__ import annotations

import csv
import datetime
import html
import os
from pathlib import Path
from typing import Optional

from .pipeline import MigrationJob


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_report(
    jobs: list[MigrationJob],
    output_path: str | os.PathLike,
    *,
    dry_run: bool = False,
    config_path: Optional[str] = None,
) -> str:
    """Write an HTML migration report and return the resolved output path.

    Parameters
    ----------
    jobs:
        List of completed :class:`~migrator.pipeline.MigrationJob` objects,
        one per processed entity type.
    output_path:
        File path where the HTML report will be written.  Parent directories
        are created if necessary.
    dry_run:
        When ``True`` a prominent "DRY RUN" banner is added to the report
        header so readers know no data was written to Liferay.
    config_path:
        Optional path to the YAML config file used for this run, shown in the
        report metadata for traceability.

    Returns
    -------
    str
        Resolved absolute path of the written report file.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    html_content = _build_html(jobs, dry_run=dry_run, config_path=config_path)
    output_path.write_text(html_content, encoding="utf-8")
    return str(output_path.resolve())


def generate_csv_report(
    jobs: list[MigrationJob],
    summary_path: str | os.PathLike,
    failures_path: str | os.PathLike,
) -> tuple[str, str]:
    """Write per-entity-type summary CSV and a detailed failures CSV.

    Parameters
    ----------
    jobs:
        List of completed :class:`~migrator.pipeline.MigrationJob` objects.
    summary_path:
        File path for the summary CSV (one row per entity type).
    failures_path:
        File path for the failures CSV (one row per failed entity).

    Returns
    -------
    tuple[str, str]
        Resolved absolute paths of ``(summary_path, failures_path)``.
    """
    summary_path = Path(summary_path)
    failures_path = Path(failures_path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    failures_path.parent.mkdir(parents=True, exist_ok=True)

    # Summary CSV
    with summary_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "entity_type", "total", "success", "failed",
            "warnings", "skipped", "duration_seconds",
        ])
        for job in jobs:
            writer.writerow([
                job.entity_type,
                job.source_count,
                job.success_count,
                job.fail_count,
                job.warn_count,
                job.skipped_count,
                f"{job.duration_seconds:.2f}" if job.duration_seconds is not None else "",
            ])
        # Totals row
        writer.writerow([
            "TOTAL",
            sum(j.source_count for j in jobs),
            sum(j.success_count for j in jobs),
            sum(j.fail_count for j in jobs),
            sum(j.warn_count for j in jobs),
            sum(j.skipped_count for j in jobs),
            "",
        ])

    # Failures CSV
    with failures_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["entity_type", "source_id", "error"])
        for job in jobs:
            for err in job.errors:
                writer.writerow([
                    job.entity_type,
                    err.get("source_id", ""),
                    err.get("error", ""),
                ])

    return str(summary_path.resolve()), str(failures_path.resolve())


# ---------------------------------------------------------------------------
# HTML building
# ---------------------------------------------------------------------------

_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 14px;
    line-height: 1.5;
    color: #24292e;
    background: #f6f8fa;
    padding: 24px;
}
h1 { font-size: 24px; margin-bottom: 4px; }
h2 { font-size: 18px; margin: 24px 0 8px; border-bottom: 1px solid #e1e4e8; padding-bottom: 4px; }
h3 { font-size: 14px; margin: 16px 0 6px; color: #586069; }
.meta { color: #586069; font-size: 12px; margin-bottom: 16px; }
.badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 600;
}
.badge-dry  { background: #fff3cd; color: #856404; border: 1px solid #ffc107; }
.banner-dry {
    background: #fff3cd;
    border: 1px solid #ffc107;
    border-radius: 6px;
    padding: 12px 16px;
    margin-bottom: 20px;
    font-weight: 600;
    color: #856404;
}
table {
    width: 100%;
    border-collapse: collapse;
    background: #fff;
    border: 1px solid #e1e4e8;
    border-radius: 6px;
    overflow: hidden;
    margin-bottom: 16px;
}
th {
    background: #f1f3f5;
    text-align: left;
    padding: 8px 12px;
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: #586069;
    border-bottom: 1px solid #e1e4e8;
}
td {
    padding: 7px 12px;
    border-bottom: 1px solid #f0f0f0;
    vertical-align: top;
}
tr:last-child td { border-bottom: none; }
tr:hover td { background: #f8f9fa; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.ok   { color: #22863a; font-weight: 600; }
.fail { color: #cb2431; font-weight: 600; }
.warn { color: #856404; font-weight: 600; }
.skip { color: #586069; }
.zero { color: #bbb; }
.err-table { font-size: 12px; }
.err-table td { font-family: "SFMono-Regular", Consolas, monospace; word-break: break-word; }
.entity-section { background: #fff; border: 1px solid #e1e4e8; border-radius: 6px;
                  padding: 12px 16px; margin-bottom: 12px; }
.totals-row td { font-weight: 700; background: #f1f3f5; border-top: 2px solid #d1d5da; }
"""


def _build_html(
    jobs: list[MigrationJob],
    dry_run: bool,
    config_path: Optional[str],
) -> str:
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")

    # ------------------------------------------------------------------
    # Header
    # ------------------------------------------------------------------
    dry_badge = ' <span class="badge badge-dry">DRY RUN</span>' if dry_run else ""
    dry_banner = (
        '<div class="banner-dry">&#9888; DRY RUN — no data was written to Liferay.</div>'
        if dry_run
        else ""
    )
    config_line = (
        f"Config: <code>{html.escape(config_path)}</code> &nbsp;|&nbsp; " if config_path else ""
    )
    meta_line = f'{config_line}Generated: {now}'

    # ------------------------------------------------------------------
    # Summary table
    # ------------------------------------------------------------------
    total_source = sum(j.source_count for j in jobs)
    total_success = sum(j.success_count for j in jobs)
    total_fail = sum(j.fail_count for j in jobs)
    total_skipped = sum(j.skipped_count for j in jobs)

    total_warn = sum(j.warn_count for j in jobs)

    summary_rows = ""
    for job in jobs:
        duration = f"{job.duration_seconds:.1f}s" if job.duration_seconds is not None else "—"
        success_cls = "ok" if job.success_count > 0 else "zero"
        fail_cls = "fail" if job.fail_count > 0 else "zero"
        warn_cls = "warn" if job.warn_count > 0 else "zero"
        skip_cls = "skip" if job.skipped_count > 0 else "zero"
        summary_rows += (
            f"<tr>"
            f'<td>{html.escape(job.entity_type)}</td>'
            f'<td class="num">{job.source_count}</td>'
            f'<td class="num {success_cls}">{job.success_count}</td>'
            f'<td class="num {fail_cls}">{job.fail_count}</td>'
            f'<td class="num {warn_cls}">{job.warn_count}</td>'
            f'<td class="num {skip_cls}">{job.skipped_count}</td>'
            f'<td class="num">{duration}</td>'
            f"</tr>\n"
        )

    totals_success_cls = "ok" if total_success > 0 else "zero"
    totals_fail_cls = "fail" if total_fail > 0 else "zero"
    totals_warn_cls = "warn" if total_warn > 0 else "zero"
    summary_rows += (
        f'<tr class="totals-row">'
        f'<td>TOTAL</td>'
        f'<td class="num">{total_source}</td>'
        f'<td class="num {totals_success_cls}">{total_success}</td>'
        f'<td class="num {totals_fail_cls}">{total_fail}</td>'
        f'<td class="num {totals_warn_cls}">{total_warn}</td>'
        f'<td class="num">{total_skipped}</td>'
        f'<td class="num">—</td>'
        f"</tr>"
    )

    summary_table = f"""
<table>
  <thead>
    <tr>
      <th>Entity Type</th>
      <th class="num">Total</th>
      <th class="num">Success</th>
      <th class="num">Failed</th>
      <th class="num">Warnings</th>
      <th class="num">Skipped</th>
      <th class="num">Duration</th>
    </tr>
  </thead>
  <tbody>
    {summary_rows}
  </tbody>
</table>
"""

    # ------------------------------------------------------------------
    # Failures section
    # ------------------------------------------------------------------
    failures_html = ""
    failed_jobs = [j for j in jobs if j.errors]
    if failed_jobs:
        failures_html = "<h2>Failures</h2>\n"
        for job in failed_jobs:
            error_rows = ""
            for err in job.errors:
                sid = html.escape(str(err.get("source_id", "?")))
                msg = html.escape(str(err.get("error", "")))
                error_rows += f"<tr><td>{sid}</td><td>{msg}</td></tr>\n"
            failures_html += f"""
<div class="entity-section">
  <h3>{html.escape(job.entity_type)} — {len(job.errors)} failure(s)</h3>
  <table class="err-table">
    <thead>
      <tr><th>Source ID</th><th>Error</th></tr>
    </thead>
    <tbody>
      {error_rows}
    </tbody>
  </table>
</div>
"""
    else:
        failures_html = "<h2>Failures</h2><p style='color:#22863a;margin-top:8px;'>No failures recorded.</p>"

    # ------------------------------------------------------------------
    # Warnings section
    # ------------------------------------------------------------------
    warnings_html = ""
    warned_jobs = [j for j in jobs if j.warnings]
    if warned_jobs:
        warnings_html = "<h2>Warnings</h2>\n"
        for job in warned_jobs:
            warn_rows = ""
            for w in job.warnings:
                sid = html.escape(str(w.get("source_id", "?")))
                msg = html.escape(str(w.get("warning", "")))
                warn_rows += f"<tr><td>{sid}</td><td>{msg}</td></tr>\n"
            warnings_html += f"""
<div class="entity-section">
  <h3>{html.escape(job.entity_type)} — {len(job.warnings)} warning(s)</h3>
  <table class="err-table">
    <thead>
      <tr><th>Source ID</th><th>Warning</th></tr>
    </thead>
    <tbody>
      {warn_rows}
    </tbody>
  </table>
</div>
"""

    # ------------------------------------------------------------------
    # Assemble
    # ------------------------------------------------------------------
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Drupal → Liferay Migration Report</title>
  <style>{_CSS}</style>
</head>
<body>
  <h1>Drupal &rarr; Liferay DXP Migration Report{dry_badge}</h1>
  <p class="meta">{meta_line}</p>
  {dry_banner}

  <h2>Summary</h2>
  {summary_table}

  {failures_html}

  {warnings_html}
</body>
</html>
"""
