"""Flask web app for the Mobi Metadata Enrichment tool.

Workflow:
  1. Open a CSV / JSON / Excel file via the landing page
  2. View all data in a spreadsheet-style AG Grid
  3. Enrich all rows or individual rows → new columns appear with online findings
  4. Export enriched data as CSV, JSON, or Excel
"""

import io
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

import pandas as pd
from flask import Flask, jsonify, redirect, render_template, request, send_file

from enrich import enrich_row, load_file, ENRICHABLE_FIELDS, _update_process_metadata
from discover import discover_landing_page, SOURCE_PRIORITY

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = "mobi-enrichment-2026"

# In-memory store: tab_id → {"df": DataFrame, "filename": str, "collection": str}
LOADED_DATA: dict = {}
ENRICH_PROGRESS: dict = {}  # tab_id → {"done": int, "total": int, "running": bool}

UPLOAD_DIR = Path(__file__).resolve().parent / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DATA_DIR = Path(__file__).resolve().parent / "data"


def _autosave(tab_id: str) -> None:
    """Serialize the current DataFrame to data/output/{stem}_autosave.json.

    Called after every mutation so progress survives app restarts.
    Silently skips on error to keep mutations non-blocking.
    """
    data = _get(tab_id)
    if not data:
        return
    try:
        stem = Path(data["filename"]).stem
        # Strip any existing _autosave suffix to avoid double suffixes
        if stem.endswith("_autosave"):
            stem = stem[: -len("_autosave")]
        save_path = DATA_DIR / "output" / f"{stem}_autosave.json"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        records = _df_to_rows(data["df"])
        with open(save_path, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2, default=str)
    except Exception:
        pass


FLAGS_DIR = DATA_DIR / "flags"
FLAGS_DIR.mkdir(parents=True, exist_ok=True)


def _flags_path(filename: str) -> Path:
    """Return sidecar flags file path for a given filename."""
    stem = Path(filename).stem
    if stem.endswith("_autosave"):
        stem = stem[: -len("_autosave")]
    return FLAGS_DIR / f"{stem}_flags.json"


def _save_flags_sidecar(tab_id: str) -> None:
    """Write current review flags to a sidecar JSON file keyed by _firestore_id."""
    data = _get(tab_id)
    if not data:
        return
    path = _flags_path(data["filename"])
    try:
        df = data["df"]
        if "_review_flag" not in df.columns:
            return
        flags = {}
        id_col = "_firestore_id" if "_firestore_id" in df.columns else None
        for idx, row in df.iterrows():
            flag = row.get("_review_flag")
            if flag is None or (isinstance(flag, float) and pd.isna(flag)):
                continue
            flag = str(flag)
            if id_col:
                key = str(row[id_col])
            else:
                key = f"{row.get('dct:title', '')}||{row.get('custom:ID', idx)}"
            flags[key] = {"flag": flag, "row_data": _serialize_row(dict(row))}
        import os
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(flags, f, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp, path)
    except Exception as e:
        import traceback; traceback.print_exc()
        print(f"[flags] Failed to save sidecar for {path}: {e}")


def _load_flags_sidecar(filename: str) -> dict:
    """Load flags from sidecar file if it exists."""
    path = _flags_path(filename)
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _apply_sidecar_flags(tab_id: str) -> int:
    """Apply sidecar flags to the loaded DataFrame. Returns count of flags applied."""
    data = _get(tab_id)
    if not data:
        return 0
    df = data["df"]
    flags = _load_flags_sidecar(data["filename"])
    if not flags:
        return 0

    if "_review_flag" not in df.columns:
        df["_review_flag"] = None

    id_col = "_firestore_id" if "_firestore_id" in df.columns else None
    count = 0
    for idx in range(len(df)):
        if id_col:
            key = str(df.at[idx, id_col])
        else:
            key = f"{df.at[idx, 'dct:title'] if 'dct:title' in df.columns else ''}||{df.at[idx, 'custom:ID'] if 'custom:ID' in df.columns else idx}"
        if key in flags:
            df.at[idx, "_review_flag"] = flags[key]["flag"]
            count += 1
    return count


def _apply_flag_row_data(tab_id: str) -> int:
    """Merge saved row_data from sidecar back into the DataFrame for flagged rows.
    Adds any columns from the saved state that don't yet exist in the DataFrame.
    Does NOT update input_columns (preserves the original schema snapshot).
    Returns count of rows restored."""
    data = _get(tab_id)
    if not data:
        return 0
    df = data["df"]
    flags = _load_flags_sidecar(data["filename"])
    if not flags:
        return 0

    id_col = "_firestore_id" if "_firestore_id" in df.columns else None
    count = 0
    for idx in range(len(df)):
        if id_col:
            key = str(df.at[idx, id_col])
        else:
            key = f"{df.at[idx, 'dct:title'] if 'dct:title' in df.columns else ''}||{df.at[idx, 'custom:ID'] if 'custom:ID' in df.columns else idx}"
        entry = flags.get(key)
        if not entry or "row_data" not in entry:
            continue
        for col, val in entry["row_data"].items():
            if col == "__df_idx":
                continue
            if col not in df.columns:
                df[col] = None
            df.at[idx, col] = val
        count += 1
    return count


# ── Helpers ───────────────────────────────────────────────────────────────────

def _tab_id():
    return request.args.get("tab", "default")


def _get(tab_id):
    return LOADED_DATA.get(tab_id)


def _store(tab_id, df, filename, collection):
    LOADED_DATA[tab_id] = {
        "df": df,
        "filename": filename,
        "collection": collection,
        "loaded_at": datetime.now().isoformat(),
        "input_columns": list(df.columns),  # snapshot of original schema at load time
    }


def _detect_collection(df: pd.DataFrame, filename: str) -> str:
    """Guess collection type from columns or filename."""
    cols = set(df.columns)
    if "dct:type" in cols or "datatoepassingen" in filename.lower():
        return "datatoepassingen"
    return "datasets"


def _original_columns(df: pd.DataFrame) -> list[str]:
    """Return column names that belong to the original data schema (not enrichment/discovery metadata)."""
    _enrich_suffixes = ("__enriched", "__status", "__original")
    _meta = {"enrichment_status", "enrichment_url", "enrichment_date",
             "discovery_status", "discovery_url", "discovery_url__original",
             "discovery_source", "discovery_confidence", "discovery_error",
             "_discovery_model", "_review_flag", "__df_idx"}
    return [c for c in df.columns
            if c not in _meta and not any(c.endswith(s) for s in _enrich_suffixes)]


def _resolve_row_idx(df: pd.DataFrame, display_idx: int, firestore_id: str | None = None) -> int:
    """Return the real DataFrame positional index for a row.

    Prefers __df_idx (stable pandas label sent from the frontend) when available,
    falls back to the display index for backwards compatibility.
    """
    if firestore_id and "_firestore_id" in df.columns:
        matches = df.index[df["_firestore_id"] == firestore_id].tolist()
        if matches:
            return matches[0]
    return display_idx


def _df_to_rows(df: pd.DataFrame) -> list[dict]:
    """Convert DataFrame to JSON-serializable list of dicts."""
    import numpy as np
    rows = []
    for idx, row in df.iterrows():
        r = {"__df_idx": int(idx)}
        for col in df.columns:
            val = row[col]
            if val is None:
                r[col] = None
            elif isinstance(val, (list, dict)):
                r[col] = json.dumps(val, ensure_ascii=False)
            elif isinstance(val, float) and pd.isna(val):
                r[col] = None
            elif isinstance(val, (np.integer,)):
                r[col] = int(val)
            elif isinstance(val, (np.floating,)):
                r[col] = None if pd.isna(val) else float(val)
            elif isinstance(val, np.bool_):
                r[col] = bool(val)
            else:
                r[col] = val
        rows.append(r)
    return rows


# ── Pages ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    input_dir = DATA_DIR / "input"
    input_files = sorted(
        [f for ext in ("*.json", "*.csv", "*.xlsx") for f in input_dir.glob(ext)],
        key=lambda f: f.name,
    )
    output_dir = DATA_DIR / "output"
    saved_sessions = []
    if output_dir.exists():
        for f in sorted(output_dir.glob("*_autosave.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            flags = _load_flags_sidecar(f.name)
            flag_count = len(flags) if flags else 0
            saved_sessions.append({
                "path": str(f),
                "name": f.name,
                "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                "size_kb": round(f.stat().st_size / 1024, 1),
                "flag_count": flag_count,
            })
    tabs = [
        {"id": tid, "filename": d["filename"], "rows": len(d["df"]), "collection": d["collection"]}
        for tid, d in LOADED_DATA.items()
    ]
    return render_template("index.html", input_files=input_files, tabs=tabs, saved_sessions=saved_sessions)


@app.route("/open", methods=["POST"])
def open_file():
    tab_id = f"tab_{int(time.time() * 1000)}"

    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        filepath = UPLOAD_DIR / f.filename
        f.save(str(filepath))
    elif "filepath" in request.form:
        filepath = Path(request.form["filepath"])
    else:
        return redirect("/")

    if not filepath.exists():
        return "File not found", 404

    try:
        records = load_file(filepath)
    except Exception as e:
        return f"Error loading file: {e}", 400

    df = pd.DataFrame(records)
    collection = _detect_collection(df, filepath.name)
    _store(tab_id, df, filepath.name, collection)
    _apply_sidecar_flags(tab_id)
    return redirect(f"/sheet?tab={tab_id}")


@app.route("/open/paste", methods=["POST"])
def open_paste():
    body = request.get_json()
    rows = body.get("rows") if body else None
    if not rows or not isinstance(rows, list):
        return jsonify({"error": "No rows provided"}), 400
    filename = (body.get("filename") or "pasted_data.csv").strip() or "pasted_data.csv"
    tab_id = f"tab_{int(time.time() * 1000)}"
    df = pd.DataFrame(rows)
    collection = _detect_collection(df, filename)
    _store(tab_id, df, filename, collection)
    return jsonify({"redirect": f"/sheet?tab={tab_id}"})


@app.route("/sheet")
def sheet():
    tab_id = _tab_id()
    data = _get(tab_id)
    if not data:
        return redirect("/")
    return render_template("sheet.html", tab_id=tab_id,
                           filename=data["filename"],
                           collection=data["collection"],
                           gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
                           openai_api_key=os.environ.get("OPENAI_API_KEY", ""))


# ── API ───────────────────────────────────────────────────────────────────────

@app.route("/api/data/<tab_id>")
def api_data(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]

    # Build ordered column list: slot enrichment/discovery siblings next to their source field
    _enrich_suffixes = ("__enriched", "__status", "__original")
    _global_enrich = ("enrichment_status", "enrichment_url", "enrichment_date")
    _discovery_cols = (
        "discovery_status", "discovery_url", "discovery_url__original",
        "discovery_source", "discovery_confidence", "discovery_error",
    )
    # Fields that get __status/__original siblings from process metadata
    _process_fields = ("dct:modified", "prov:wasAttributedTo")
    _hidden_cols = {"_discovery_model", "_discovery_status_pre_review", "_manually_edited", "_review_flag", "__df_idx"}  # transient, not shown in grid
    _skip = set(_global_enrich) | set(_discovery_cols) | _hidden_cols
    ordered_cols = []
    for col in df.columns:
        if col in _skip:
            continue
        ordered_cols.append(col)
        # Slot enrichable field siblings
        if col in ENRICHABLE_FIELDS:
            for suf in _enrich_suffixes:
                sibling = f"{col}{suf}"
                if sibling in df.columns:
                    ordered_cols.append(sibling)
                    _skip.add(sibling)
        # Slot process metadata siblings (dct:modified, prov:wasAttributedTo)
        if col in _process_fields:
            for suf in ("__status", "__original"):
                sibling = f"{col}{suf}"
                if sibling in df.columns and sibling not in _skip:
                    ordered_cols.append(sibling)
                    _skip.add(sibling)
        if col == "dcat:landingPage":
            for disc in _discovery_cols:
                if disc in df.columns:
                    ordered_cols.append(disc)
    for g in _global_enrich:
        if g in df.columns:
            ordered_cols.append(g)

    # Build AG Grid column definitions
    enriched_suffixes = ("__enriched", "__status", "__original",
                         "enrichment_url", "enrichment_status", "enrichment_date")
    columns = []
    for col in ordered_cols:
        is_discovery = col in _discovery_cols
        is_enriched = (not is_discovery) and any(col.endswith(s) or col == s for s in enriched_suffixes)
        header_class = "discovery-header" if is_discovery else ("enriched-header" if is_enriched else "")
        col_def = {
            "field": col,
            "headerName": col,
            "editable": True,
            "resizable": True,
            "sortable": True,
            "filter": True,
            "headerClass": header_class,
        }
        # Width hints
        if "description" in col.lower():
            col_def.update({"width": 350, "wrapText": True, "autoHeight": True})
        elif col == "dct:title":
            col_def.update({"width": 250, "pinned": "left"})
        elif "title" in col.lower():
            col_def["width"] = 220
        elif col.endswith("__status") or col == "enrichment_status" or col == "discovery_status":
            col_def["width"] = 140 if col == "discovery_status" else 120
        elif col.endswith("__enriched"):
            col_def["width"] = 220
        elif col.endswith("__original"):
            col_def["width"] = 200
        elif "keyword" in col.lower() or "theme" in col.lower():
            col_def["width"] = 200
        else:
            col_def["width"] = 160

        columns.append(col_def)

    rows = _df_to_rows(df)
    if data.get("fresh_session"):
        for row in rows:
            row["_review_flag"] = None

    return jsonify({
        "columns": columns,
        "rows": rows,
        "filename": data["filename"],
        "collection": data["collection"],
        "total": len(df),
        "original_columns": _original_columns(df),
    })


@app.route("/api/enrich/<tab_id>", methods=["POST"])
def api_enrich(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    if ENRICH_PROGRESS.get(tab_id, {}).get("running"):
        return jsonify({"error": "Enrichment already running"}), 409

    body = request.get_json() or {}
    row_indices = body.get("rows")  # None = all rows

    thread = threading.Thread(target=_run_enrichment, args=(tab_id, row_indices), daemon=True)
    thread.start()
    return jsonify({"ok": True})


@app.route("/api/enrich-row/<tab_id>/<int:row_idx>", methods=["POST"])
def api_enrich_row(tab_id, row_idx):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400

    row_dict = _row_to_dict(df, row_idx)

    # Determine attribution: AI model if discovery ran, else generic
    discovery_model = row_dict.get("_discovery_model")
    attribution = discovery_model if discovery_model else "Mobi Enrichment"

    enriched = enrich_row(row_dict, attribution=attribution)

    for key, val in enriched.items():
        if key not in df.columns:
            df[key] = None
        df.at[row_idx, key] = val

    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(enriched)})


@app.route("/api/discover-row/<tab_id>/<int:row_idx>", methods=["POST"])
def api_discover_row(tab_id, row_idx):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400

    provider = body.get("provider", "gemini")
    api_key = body.get("api_key", "")
    model = body.get("model", "")
    force_llm = bool(body.get("force_llm", False))

    row_dict = _row_to_dict(df, row_idx)
    result = discover_landing_page(row_dict, api_key=api_key, provider=provider, model=model,
                                   force_llm=force_llm)

    # Update process metadata when discovery changed dcat:landingPage
    if result.get("discovery_status") in ("improved", "found", "rerouted"):
        attribution = result.get("_discovery_model") or "Mobi Enrichment"
        _update_process_metadata(result, row_dict, attribution)

    for key, val in result.items():
        if key not in df.columns:
            df[key] = None
        df.at[row_idx, key] = val

    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(_row_to_dict(df, row_idx))})


@app.route("/api/enrich-progress/<tab_id>")
def api_enrich_progress(tab_id):
    prog = ENRICH_PROGRESS.get(tab_id, {"done": 0, "total": 0, "running": False})
    return jsonify(prog)


@app.route("/api/cell/<tab_id>", methods=["POST"])
def api_cell(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    body = request.get_json()
    df = data["df"]
    col = body.get("col")
    if col not in df.columns:
        return jsonify({"error": f"Column '{col}' not found"}), 400
    df.at[body["row"], col] = body.get("value")
    _autosave(tab_id)
    return jsonify({"ok": True})


@app.route("/api/add-rows/<tab_id>", methods=["POST"])
def api_add_rows(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    body = request.get_json()
    rows = body.get("rows")
    if not rows or not isinstance(rows, list):
        return jsonify({"error": "No rows provided"}), 400

    df = data["df"]
    orig_cols = _original_columns(df)
    orig_set = set(orig_cols)

    # Determine starting custom:ID
    next_id = None
    if "custom:ID" in orig_set:
        max_id = pd.to_numeric(df["custom:ID"], errors="coerce").max()
        next_id = int(max_id) + 1 if pd.notna(max_id) else 1

    ts = int(time.time() * 1000)
    new_rows = []
    for i, row in enumerate(rows):
        title = (row.get("dct:title") or "").strip()
        if not title:
            return jsonify({"error": f"Row {i + 1} is missing dct:title"}), 400

        clean = {}
        for col in orig_cols:
            val = row.get(col)
            if isinstance(val, str) and val.strip() == "":
                val = None
            clean[col] = val

        if next_id is not None:
            clean["custom:ID"] = next_id
            next_id += 1
        if "_firestore_id" in orig_set and not clean.get("_firestore_id"):
            clean["_firestore_id"] = f"local_{ts}_{i}"

        new_rows.append(clean)

    start_idx = len(df)
    new_df = pd.DataFrame(new_rows, columns=orig_cols)
    data["df"] = pd.concat([df, new_df], ignore_index=True)
    _autosave(tab_id)
    return jsonify({"ok": True, "added": len(new_rows), "total": len(data["df"]), "start_idx": start_idx})


def _export_columns(df, strategy: str, data: dict | None = None) -> list:
    """Return the ordered list of columns to include for the given export strategy."""
    _hidden = {"_discovery_model", "_manually_edited"}  # transient columns never exported
    all_cols = [c for c in df.columns.tolist() if c not in _hidden]
    if strategy == "clean":
        # Exact input schema: only columns that existed at load time, in original order.
        # Enriched values are already baked into the original field columns by the revert/apply logic.
        input_cols = data.get("input_columns", []) if data else []
        return [c for c in input_cols if c in df.columns]
    if strategy == "full" or strategy not in ("merged", "compare"):
        return all_cols
    aux_patterns = ("__enriched", "__status", "__original", "enrichment_url")
    discovery_patterns = ("discovery_status", "discovery_url", "discovery_url__original",
                          "discovery_source", "discovery_confidence", "discovery_error",
                          "_discovery_model")
    if strategy == "merged":
        # Original schema columns + minimal provenance (enrichment_status, enrichment_date)
        # Also excludes discovery metadata columns — dcat:landingPage keeps the discovered URL
        return [c for c in all_cols
                if not any(c.endswith(p) or c == p for p in aux_patterns)
                and c not in discovery_patterns]
    if strategy == "compare":
        keep = {"enrichment_status", "enrichment_date"}
        for f in ENRICHABLE_FIELDS:
            keep.update({f, f + "__original", f + "__status"})
        return [c for c in all_cols if c in keep]
    return all_cols


@app.route("/api/export/<tab_id>/<fmt>", methods=["GET", "POST"])
def api_export(tab_id, fmt):
    data = _get(tab_id)
    if not data:
        return "No data loaded", 404

    # POST body may contain strategy + reverts; GET uses query params only
    if request.method == "POST":
        body = request.get_json() or {}
        strategy = body.get("strategy", "full")
        reverts = body.get("reverts", [])
    else:
        strategy = request.args.get("strategy", "full")
        reverts = []

    df_full = data["df"].copy()

    # Apply reverts: restore original values for specified rows/fields
    for revert in reverts:
        row_idx = revert.get("row_idx")
        fields = revert.get("fields")  # None = all enrichable fields
        if row_idx is None or row_idx < 0 or row_idx >= len(df_full):
            continue
        _all_revertable = list(ENRICHABLE_FIELDS) + ["dct:modified", "prov:wasAttributedTo", "dcat:landingPage"]
        target_fields = fields if fields else _all_revertable
        for field in target_fields:
            if field == "dcat:landingPage":
                # Discovery changes — revert using discovery_url__original
                if "discovery_status" not in df_full.columns:
                    continue
                disc_status = _safe_str(df_full.at[row_idx, "discovery_status"])
                if disc_status in ("improved", "rerouted"):
                    orig_url = _safe_str(df_full.at[row_idx, "discovery_url__original"]) if "discovery_url__original" in df_full.columns else None
                    df_full.at[row_idx, "dcat:landingPage"] = orig_url
                elif disc_status == "found":
                    df_full.at[row_idx, "dcat:landingPage"] = None
                continue
            if field not in df_full.columns:
                continue
            status_col = f"{field}__status"
            original_col = f"{field}__original"
            status = None
            if status_col in df_full.columns:
                v = df_full.at[row_idx, status_col]
                status = None if (v is None or (isinstance(v, float) and pd.isna(v))) else v
            if status == "updated" and original_col in df_full.columns:
                df_full.at[row_idx, field] = df_full.at[row_idx, original_col]
            elif status == "enriched":
                df_full.at[row_idx, field] = None

    cols = _export_columns(df_full, strategy, data)
    df = df_full[cols]
    stem = Path(data["filename"]).stem
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    suffix = f"_{strategy}" if strategy != "full" else ""

    if fmt == "csv":
        csv_str = df.to_csv(index=False, encoding="utf-8-sig")
        buf = io.BytesIO(csv_str.encode("utf-8-sig"))
        return send_file(buf, mimetype="text/csv",
                         download_name=f"{stem}_enriched{suffix}_{ts}.csv", as_attachment=True)

    elif fmt == "json":
        records = []
        for _, row in df.iterrows():
            r = {}
            for col in df.columns:
                val = row[col]
                r[col] = None if (val is None or (not isinstance(val, (str, list, dict)) and pd.isna(val))) else val
            records.append(r)
        buf = io.BytesIO(json.dumps(records, ensure_ascii=False, indent=2, default=str).encode("utf-8"))
        return send_file(buf, mimetype="application/json",
                         download_name=f"{stem}_enriched{suffix}_{ts}.json", as_attachment=True)

    elif fmt == "xlsx":
        buf = io.BytesIO()
        df.to_excel(buf, index=False, engine="openpyxl")
        buf.seek(0)
        return send_file(buf,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         download_name=f"{stem}_enriched{suffix}_{ts}.xlsx", as_attachment=True)

    return f"Unknown format: {fmt}", 400


# ── Diff & Stats API ────────────────────────────────────────────────────────

def _safe_str(val):
    """Convert a DataFrame cell to a safe JSON-serializable string or None."""
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    return str(val)


@app.route("/api/diff/<tab_id>")
def api_diff(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    changed_rows = []
    total_cells = 0

    for idx in range(len(df)):
        changes = []
        for field in ENRICHABLE_FIELDS:
            status_col = f"{field}__status"
            enriched_col = f"{field}__enriched"
            original_col = f"{field}__original"
            if status_col not in df.columns:
                continue
            status = _safe_str(df.at[idx, status_col])
            if status in ("updated", "enriched"):
                orig = _safe_str(df.at[idx, original_col]) if original_col in df.columns else None
                enriched = _safe_str(df.at[idx, enriched_col]) if enriched_col in df.columns else None
                changes.append({
                    "field": field,
                    "status": status,
                    "original": orig,
                    "enriched": enriched,
                })
                total_cells += 1

        # Include dcat:landingPage changes from discovery
        if "discovery_status" in df.columns and "dcat:landingPage" in df.columns:
            disc_status = _safe_str(df.at[idx, "discovery_status"])
            if disc_status in ("improved", "rerouted"):
                orig_url = _safe_str(df.at[idx, "discovery_url__original"]) if "discovery_url__original" in df.columns else None
                new_url = _safe_str(df.at[idx, "dcat:landingPage"])
                changes.append({
                    "field": "dcat:landingPage",
                    "status": disc_status,
                    "original": orig_url,
                    "enriched": new_url,
                })
                total_cells += 1
            elif disc_status == "found":
                new_url = _safe_str(df.at[idx, "dcat:landingPage"])
                if new_url:
                    changes.append({
                        "field": "dcat:landingPage",
                        "status": "found",
                        "original": None,
                        "enriched": new_url,
                    })
                    total_cells += 1
        if changes:
            title = _safe_str(df.at[idx, "dct:title"]) if "dct:title" in df.columns else None
            changed_rows.append({
                "row_idx": idx,
                "row_num": idx + 1,
                "title": title,
                "changes": changes,
            })

    return jsonify({
        "total_rows": len(df),
        "changed_rows": len(changed_rows),
        "changed_cells": total_cells,
        "rows": changed_rows,
    })


@app.route("/api/stats/<tab_id>")
def api_stats(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    total = len(df)

    # Discovery status distribution
    discovery = {}
    if "discovery_status" in df.columns:
        for val in df["discovery_status"]:
            s = _safe_str(val) or "not_run"
            discovery[s] = discovery.get(s, 0) + 1
    else:
        discovery["not_run"] = total

    # Enrichment status distribution
    enrichment = {}
    if "enrichment_status" in df.columns:
        for val in df["enrichment_status"]:
            s = _safe_str(val) or "not_run"
            enrichment[s] = enrichment.get(s, 0) + 1
    else:
        enrichment["not_run"] = total

    # Top landing page domains
    domain_counts = {}
    if "dcat:landingPage" in df.columns:
        from urllib.parse import urlparse as _urlparse
        for val in df["dcat:landingPage"]:
            url = _safe_str(val)
            if url and url.startswith(("http://", "https://")):
                try:
                    domain = _urlparse(url).netloc.lower().lstrip("www.")
                except Exception:
                    domain = "unknown"
                domain_counts[domain] = domain_counts.get(domain, 0) + 1
    top_domains = sorted(domain_counts.items(), key=lambda x: -x[1])[:15]

    # Field-level enrichment stats
    field_stats = {}
    for field in ENRICHABLE_FIELDS:
        status_col = f"{field}__status"
        counts = {}
        if status_col in df.columns:
            for val in df[status_col]:
                s = _safe_str(val) or "not_run"
                counts[s] = counts.get(s, 0) + 1
        else:
            counts["not_run"] = total
        field_stats[field] = counts

    # Discovery confidence distribution
    discovery_confidence = {}
    if "discovery_confidence" in df.columns:
        for val in df["discovery_confidence"]:
            s = _safe_str(val) or "not_run"
            discovery_confidence[s] = discovery_confidence.get(s, 0) + 1
    else:
        discovery_confidence["not_run"] = total

    # Discovery sources (domains where pages were found)
    discovery_sources = {}
    if "discovery_source" in df.columns:
        for val in df["discovery_source"]:
            s = _safe_str(val)
            if s:
                discovery_sources[s] = discovery_sources.get(s, 0) + 1

    # Review decisions across all enrichable fields + discovery
    review_decisions = {"accepted": 0, "rejected": 0}
    _review_status_cols = [f"{f}__status" for f in ENRICHABLE_FIELDS] + ["discovery_status"]
    for sc in _review_status_cols:
        if sc not in df.columns:
            continue
        for val in df[sc]:
            s = _safe_str(val)
            if s == "accepted":
                review_decisions["accepted"] += 1
            elif s == "rejected":
                review_decisions["rejected"] += 1

    # URL coverage after discovery
    url_count = 0
    if "dcat:landingPage" in df.columns:
        for val in df["dcat:landingPage"]:
            url = _safe_str(val)
            if url and url.startswith(("http://", "https://")):
                url_count += 1

    # Manual edits count
    manually_edited_count = 0
    if "_manually_edited" in df.columns:
        manually_edited_count = int(df["_manually_edited"].fillna(False).astype(bool).sum())

    # Data completeness — % of rows that have a non-null value for each key field
    completeness_fields = [
        "dct:title", "dct:description", "dct:publisher", "dct:issued",
        "dcat:landingPage", "dcat:keyword", "custom:transportMode",
        "custom:directorate", "custom:broadProsperityTheme",
    ]
    completeness = {}
    for field in completeness_fields:
        if field not in df.columns:
            continue
        filled = 0
        for val in df[field]:
            v = _safe_str(val)
            if v and v not in ("None", "[]", ""):
                filled += 1
        completeness[field] = {"filled": filled, "empty": total - filled}

    return jsonify({
        "total_rows": total,
        "url_count": url_count,
        "manually_edited_count": manually_edited_count,
        "discovery": discovery,
        "enrichment": enrichment,
        "top_domains": [{"domain": d, "count": c} for d, c in top_domains],
        "field_stats": field_stats,
        "discovery_confidence": discovery_confidence,
        "discovery_sources": discovery_sources,
        "review_decisions": review_decisions,
        "completeness": completeness,
    })


@app.route("/api/accept-discovery/<tab_id>/<int:row_idx>", methods=["POST"])
def api_accept_discovery(tab_id, row_idx):
    """Accept current URL for a pending_review row without running LLM search.

    For Case A (low-confidence PLOOI match): applies the discovery_url to dcat:landingPage.
    For Case B (no result): accepts the existing dcat:landingPage as-is.
    Sets discovery_status to "accepted_as_is" in both cases.
    """
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400

    if "discovery_status" not in df.columns:
        df["discovery_status"] = None
    if "discovery_url" not in df.columns:
        df["discovery_url"] = None
    if "discovery_source" not in df.columns:
        df["discovery_source"] = None
    if "discovery_confidence" not in df.columns:
        df["discovery_confidence"] = None

    disc_status = _safe_str(df.at[row_idx, "discovery_status"])
    if disc_status != "pending_review":
        return jsonify({"error": "Row is not pending_review"}), 400

    # Check if there's a PLOOI candidate URL (Case A) or not (Case B)
    candidate_url = None
    if "discovery_url" in df.columns:
        v = df.at[row_idx, "discovery_url"]
        if v and not (isinstance(v, float) and pd.isna(v)):
            candidate_url = str(v)

    from discover import _domain as _disc_domain
    if candidate_url:
        # Case A: apply the low-confidence PLOOI match
        # Save the original URL before overwriting
        existing_url = _safe_str(df.at[row_idx, "dcat:landingPage"]) if "dcat:landingPage" in df.columns else None
        if "discovery_url__original" not in df.columns:
            df["discovery_url__original"] = None
        df.at[row_idx, "discovery_url__original"] = existing_url
        df.at[row_idx, "dcat:landingPage"] = candidate_url
        df.at[row_idx, "discovery_source"] = _disc_domain(candidate_url)
        df.at[row_idx, "discovery_confidence"] = "medium"
    else:
        # Case B: accept current URL as-is (dcat:landingPage unchanged)
        current_url = _safe_str(df.at[row_idx, "dcat:landingPage"]) if "dcat:landingPage" in df.columns else None
        df.at[row_idx, "discovery_url"] = current_url
        df.at[row_idx, "discovery_source"] = _disc_domain(current_url) if current_url else None
        df.at[row_idx, "discovery_confidence"] = "medium"

    df.at[row_idx, "discovery_status"] = "accepted_as_is"

    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(_row_to_dict(df, row_idx))})


@app.route("/api/accept-title/<tab_id>/<int:row_idx>", methods=["POST"])
def api_accept_title(tab_id, row_idx):
    """Accept an enriched title that was flagged as low_similarity."""
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400

    title_status = _safe_str(df.at[row_idx, "dct:title__status"]) if "dct:title__status" in df.columns else None
    if title_status != "low_similarity":
        return jsonify({"error": "Title is not low_similarity"}), 400

    enriched_title = _safe_str(df.at[row_idx, "dct:title__enriched"]) if "dct:title__enriched" in df.columns else None
    if not enriched_title:
        return jsonify({"error": "No enriched title available"}), 400

    # Preserve original title
    original_title = _safe_str(df.at[row_idx, "dct:title"])
    if "dct:title__original" not in df.columns:
        df["dct:title__original"] = None
    df.at[row_idx, "dct:title__original"] = original_title

    # Apply the enriched title
    df.at[row_idx, "dct:title"] = enriched_title
    df.at[row_idx, "dct:title__status"] = "accepted"

    # Update enrichment_status
    if _safe_str(df.at[row_idx, "enrichment_status"]) == "low_similarity":
        df.at[row_idx, "enrichment_status"] = "updated"

    # Update process metadata
    row_dict = _row_to_dict(df, row_idx)
    _update_process_metadata(row_dict, {"dct:title": original_title}, "Mobi Enrichment (accepted)")
    for key, val in row_dict.items():
        if key.startswith("dct:modified") or key.startswith("prov:wasAttributedTo"):
            if key not in df.columns:
                df[key] = None
            df.at[row_idx, key] = val

    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(_row_to_dict(df, row_idx))})


@app.route("/api/flag-rows/<tab_id>", methods=["POST"])
def api_flag_rows(tab_id):
    """Set review flags on rows. Body: {firestore_ids: [...], flag: ...} or legacy {rows: [idx, ...], flag: ...}."""
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    body = request.get_json()
    df_idx = body.get("__df_idx")        # single-row: stable DataFrame index
    firestore_ids = body.get("firestore_ids")  # bulk: list of _firestore_id values
    rows = body.get("rows")              # legacy bulk fallback
    flag = body.get("flag")              # "reviewed", "final", or None to clear

    if df_idx is None and not firestore_ids and not rows:
        return jsonify({"error": "No rows provided"}), 400
    if flag is not None and flag not in ("reviewed", "final"):
        return jsonify({"error": "Invalid flag value"}), 400

    df = data["df"]
    if "_review_flag" not in df.columns:
        df["_review_flag"] = None

    data.pop("fresh_session", None)  # user is actively flagging — exit fresh mode

    if df_idx is not None:
        # Single-row path — uses stable __df_idx, always correct regardless of sort
        idx = int(df_idx)
        if 0 <= idx < len(df):
            df.at[idx, "_review_flag"] = flag
        flagged = 1
    elif firestore_ids and "_firestore_id" in df.columns:
        # Bulk path via firestore id
        id_set = set(fid for fid in firestore_ids if fid is not None)
        mask = df["_firestore_id"].isin(id_set)
        df.loc[mask, "_review_flag"] = flag
        flagged = int(mask.sum())
    else:
        # Legacy bulk fallback
        for idx in (rows or []):
            if isinstance(idx, int) and 0 <= idx < len(df):
                df.at[idx, "_review_flag"] = flag
        flagged = len(rows or [])

    _save_flags_sidecar(tab_id)
    _autosave(tab_id)
    return jsonify({"ok": True, "flagged": flagged})


@app.route("/api/flags-preview/<tab_id>")
def api_flags_preview(tab_id):
    """Return how many flagged rows have saved row_data in the sidecar."""
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    flags = _load_flags_sidecar(data["filename"])
    with_data = sum(1 for v in flags.values() if "row_data" in v)
    reviewed = sum(1 for v in flags.values() if v.get("flag") == "reviewed" and "row_data" in v)
    final = sum(1 for v in flags.values() if v.get("flag") == "final" and "row_data" in v)
    return jsonify({"flagged_with_data": with_data, "reviewed": reviewed, "final": final})


@app.route("/api/apply-flag-data/<tab_id>", methods=["POST"])
def api_apply_flag_data(tab_id):
    """Merge saved row_data from sidecar into the DataFrame for flagged rows."""
    if not _get(tab_id):
        return jsonify({"error": "No data loaded"}), 404
    count = _apply_flag_row_data(tab_id)
    return jsonify({"ok": True, "applied": count})


@app.route("/api/flags/<tab_id>")
def api_flags(tab_id):
    """Return flag counts for the toolbar."""
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    df = data["df"]
    if "_review_flag" not in df.columns:
        return jsonify({"reviewed": 0, "final": 0, "unflagged": len(df)})
    reviewed = int((df["_review_flag"] == "reviewed").sum())
    final = int((df["_review_flag"] == "final").sum())
    return jsonify({"reviewed": reviewed, "final": final, "unflagged": len(df) - reviewed - final})


@app.route("/api/clear-flags/<tab_id>", methods=["POST"])
def api_clear_flags(tab_id):
    """Mark session as 'fresh' so flags are hidden in the grid without modifying DataFrame or sidecar."""
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    data["fresh_session"] = True
    return jsonify({"ok": True})


@app.route("/api/reset/<tab_id>", methods=["POST"])
def api_reset(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404

    body = request.get_json() or {}
    scope = body.get("scope", "all")  # "enrichment", "discovery", or "all"
    df = data["df"]
    dropped = []

    if scope in ("enrichment", "all"):
        # Fields to restore: enrichable fields + process metadata
        _restore_fields = list(ENRICHABLE_FIELDS) + ["dct:modified", "prov:wasAttributedTo"]

        # Restore original field values before dropping columns
        for field in _restore_fields:
            status_col = f"{field}__status"
            original_col = f"{field}__original"
            if status_col not in df.columns:
                continue
            for idx in range(len(df)):
                status = _safe_str(df.at[idx, status_col])
                if status == "updated" and original_col in df.columns:
                    df.at[idx, field] = df.at[idx, original_col]
                elif status == "enriched":
                    df.at[idx, field] = None
                elif status == "accepted":
                    # accepted-from-updated: has __original → restore it
                    # accepted-from-enriched: no __original → clear to None
                    if original_col in df.columns:
                        orig_val = df.at[idx, original_col]
                        if orig_val is not None and not (isinstance(orig_val, float) and pd.isna(orig_val)):
                            df.at[idx, field] = orig_val
                        else:
                            df.at[idx, field] = None
                    else:
                        df.at[idx, field] = None
                # rejected: field already restored by review endpoint — no action needed

        # Drop enrichment columns
        enrich_drop = {"enrichment_status", "enrichment_url", "enrichment_date"}
        for field in _restore_fields:
            enrich_drop.update({f"{field}__enriched", f"{field}__status", f"{field}__original"})
        to_drop = [c for c in enrich_drop if c in df.columns]
        if to_drop:
            df.drop(columns=to_drop, inplace=True)
            dropped.extend(to_drop)

    if scope in ("discovery", "all"):
        # Restore original landing pages before dropping columns
        if "discovery_status" in df.columns:
            for idx in range(len(df)):
                status = _safe_str(df.at[idx, "discovery_status"])
                if status in ("improved", "rerouted") and "discovery_url__original" in df.columns:
                    orig = df.at[idx, "discovery_url__original"]
                    if orig and not (isinstance(orig, float) and pd.isna(orig)):
                        df.at[idx, "dcat:landingPage"] = orig
                    else:
                        df.at[idx, "dcat:landingPage"] = None
                elif status == "found":
                    df.at[idx, "dcat:landingPage"] = None
                # pending_review and already_sufficient: dcat:landingPage was not changed — nothing to restore

        # Drop discovery columns (including transient helpers)
        disc_drop = ["discovery_status", "discovery_url", "discovery_url__original",
                     "discovery_source", "discovery_confidence", "discovery_error",
                     "_discovery_model", "_discovery_status_pre_review"]
        to_drop = [c for c in disc_drop if c in df.columns]
        if to_drop:
            df.drop(columns=to_drop, inplace=True)
            dropped.extend(to_drop)

    _autosave(tab_id)
    labels = {"enrichment": "enrichment", "discovery": "discovery", "all": "all"}
    return jsonify({
        "ok": True,
        "message": f"Reset {labels.get(scope, scope)}: removed {len(dropped)} columns",
        "dropped": dropped,
    })


@app.route("/api/discard-discovery/<tab_id>/<int:row_idx>", methods=["POST"])
def api_discard_discovery(tab_id, row_idx):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400
    prev_status = _safe_str(df.at[row_idx, "discovery_status"]) if "discovery_status" in df.columns else ""
    # Restore original landing page if discovery had replaced it
    if prev_status in ("improved", "rerouted") and "discovery_url__original" in df.columns:
        orig = df.at[row_idx, "discovery_url__original"]
        df.at[row_idx, "dcat:landingPage"] = orig if (orig and not (isinstance(orig, float) and pd.isna(orig))) else None
    elif prev_status == "found":
        df.at[row_idx, "dcat:landingPage"] = None
    df.at[row_idx, "discovery_status"] = "discarded"
    for col in ("discovery_url", "discovery_url__original", "discovery_confidence", "discovery_source", "discovery_error"):
        if col in df.columns:
            df.at[row_idx, col] = None
    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(_row_to_dict(df, row_idx))})


@app.route("/api/discard-discovery-bulk/<tab_id>", methods=["POST"])
def api_discard_discovery_bulk(tab_id):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    body = request.get_json() or {}
    rows = body.get("df_indices") or body.get("rows", [])
    df = data["df"]
    for idx in rows:
        if 0 <= idx < len(df):
            prev_status = _safe_str(df.at[idx, "discovery_status"]) if "discovery_status" in df.columns else ""
            if prev_status in ("improved", "rerouted") and "discovery_url__original" in df.columns:
                orig = df.at[idx, "discovery_url__original"]
                df.at[idx, "dcat:landingPage"] = orig if (orig and not (isinstance(orig, float) and pd.isna(orig))) else None
            elif prev_status == "found":
                df.at[idx, "dcat:landingPage"] = None
            df.at[idx, "discovery_status"] = "discarded"
            for col in ("discovery_url", "discovery_url__original", "discovery_confidence", "discovery_source", "discovery_error"):
                if col in df.columns:
                    df.at[idx, col] = None
    _autosave(tab_id)
    return jsonify({"ok": True, "discarded": len(rows)})


def _revert_enrichment_row(df: pd.DataFrame, idx: int):
    """Revert enrichment for a single row — same logic as api_reset scope=enrichment, one row."""
    from enrich import ENRICHABLE_FIELDS
    row = df.loc[idx]

    def _safe(val):
        return None if (val is None or (isinstance(val, float) and pd.isna(val))) else val

    for field in ENRICHABLE_FIELDS:
        status = _safe(row.get(f"{field}__status"))
        if status == "updated":
            df.at[idx, field] = _safe(row.get(f"{field}__original"))
        elif status == "enriched":
            df.at[idx, field] = None
        for col in (f"{field}__enriched", f"{field}__status", f"{field}__original"):
            if col in df.columns:
                df.at[idx, col] = None

    for col in ("enrichment_status", "enrichment_url", "enrichment_date"):
        if col in df.columns:
            df.at[idx, col] = None

    for field in ("dct:modified", "prov:wasAttributedTo"):
        status = _safe(row.get(f"{field}__status"))
        if status == "updated":
            df.at[idx, field] = _safe(row.get(f"{field}__original"))
        elif status == "enriched":
            df.at[idx, field] = None
        for col in (f"{field}__status", f"{field}__original"):
            if col in df.columns:
                df.at[idx, col] = None


@app.route("/api/reset-row/<tab_id>/<int:row_idx>", methods=["POST"])
def api_reset_row(tab_id, row_idx):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    df = data["df"]
    body = request.get_json() or {}
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400
    _revert_enrichment_row(df, row_idx)
    _autosave(tab_id)
    return jsonify({"ok": True, "row": _serialize_row(_row_to_dict(df, row_idx))})


@app.route("/api/manual-edit/<tab_id>/<int:row_idx>", methods=["POST"])
def api_manual_edit(tab_id, row_idx):
    data = _get(tab_id)
    if not data:
        return jsonify({"error": "No data loaded"}), 404
    body = request.get_json() or {}
    fields = body.get("fields", {})
    df = data["df"]
    row_idx = int(body.get("__df_idx", row_idx))
    if row_idx < 0 or row_idx >= len(df):
        return jsonify({"error": "Row index out of range"}), 400
    # Allow any original schema column; block internal/enrichment metadata
    _blocked = {
        "_firestore_id", "custom:ID", "id2", "_manually_edited",
        "dct:modified", "prov:wasAttributedTo",
        "enrichment_status", "enrichment_url", "enrichment_date",
        "discovery_status", "discovery_url", "discovery_url__original",
        "discovery_source", "discovery_confidence", "discovery_error",
        "_discovery_model",
    }
    for col, val in fields.items():
        if col in _blocked or col.endswith(("__enriched", "__status", "__original")):
            continue
        if col not in df.columns:
            df[col] = None
        df.at[row_idx, col] = val if val else None
    df.at[row_idx, "_manually_edited"] = True
    _autosave(tab_id)
    return jsonify({"ok": True})


@app.route("/help")
def help_page():
    return render_template("help.html")


@app.route("/dashboard")
def dashboard():
    tabs = [
        {"id": tid, "filename": d["filename"], "rows": len(d["df"]), "collection": d["collection"]}
        for tid, d in LOADED_DATA.items()
    ]
    selected_tab = request.args.get("tab", "")
    return render_template("dashboard.html", tabs=tabs, selected_tab=selected_tab)


# ── Background enrichment ─────────────────────────────────────────────────────

def _run_enrichment(tab_id: str, row_indices):
    data = _get(tab_id)
    if not data:
        return

    df = data["df"]
    indices = row_indices if row_indices is not None else list(range(len(df)))
    ENRICH_PROGRESS[tab_id] = {"done": 0, "total": len(indices), "running": True}

    for i, idx in enumerate(indices):
        row_dict = _row_to_dict(df, idx)
        discovery_model = row_dict.get("_discovery_model")
        attribution = discovery_model if discovery_model else "Mobi Enrichment"
        enriched = enrich_row(row_dict, attribution=attribution)
        for key, val in enriched.items():
            if key not in df.columns:
                df[key] = None
            df.at[idx, key] = val
        ENRICH_PROGRESS[tab_id]["done"] = i + 1

    ENRICH_PROGRESS[tab_id]["running"] = False
    _autosave(tab_id)


def _row_to_dict(df: pd.DataFrame, idx: int) -> dict:
    """Extract a row as a clean dict (no NaN)."""
    row = {"__df_idx": int(idx)}
    for col in df.columns:
        val = df.at[idx, col]
        if val is None:
            row[col] = None
        elif isinstance(val, float) and pd.isna(val):
            row[col] = None
        else:
            row[col] = val
    return row


def _serialize_row(row: dict) -> dict:
    import numpy as np
    out = {}
    for k, v in row.items():
        if v is None:
            out[k] = None
        elif isinstance(v, (list, dict)):
            out[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, float) and pd.isna(v):
            out[k] = None
        elif isinstance(v, np.integer):
            out[k] = int(v)
        elif isinstance(v, np.floating):
            out[k] = None if pd.isna(v) else float(v)
        elif isinstance(v, np.bool_):
            out[k] = bool(v)
        else:
            out[k] = v
    return out


if __name__ == "__main__":
    print("\n  Mobi Metadata Enrichment Tool")
    print("  Open http://localhost:5001 in your browser\n")
    app.run(debug=True, port=5001, use_reloader=False)
