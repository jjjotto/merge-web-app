"""Core file parsing, key matching, merging, and export logic."""

from __future__ import annotations

import csv
import gzip
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
import pandas as pd
from Bio import SeqIO

SUPPORTED_EXTENSIONS: list[str] = [
    "csv",
    "tsv",
    "txt",
    "xlsx",
    "xls",
    "fasta",
    "fa",
    "faa",
    "json",
    "parquet",
    "gz",
]

# Plain-English merge modes for Annotate File(s) (code, label, help_text, pandas_how)
MERGE_MODES: list[tuple[str, str, str, str]] = [
    (
        "enrich",
        "Keep all rows from each file and add matching annotations",
        "Every row in each file stays, with matching annotation columns attached.",
        "left",
    ),
    (
        "matched_only",
        "Keep only rows that match the annotation file",
        "Drops rows that do not have a match in the annotation file.",
        "inner",
    ),
    (
        "combine_all",
        "Keep all rows from both the file and annotation file",
        "Keeps every row from both files, even if unmatched.",
        "outer",
    ),
    (
        "keep_lookup",
        "Keep all rows from the annotation file and attach matches",
        "Keeps every row from the annotation file and brings in matching columns from the file.",
        "right",
    ),
]

# Plain-English merge modes for multi-file unified merging
UNIFIED_MERGE_MODES: list[tuple[str, str, str, str]] = [
    (
        "combine_all",
        "Combine all unique IDs across all files",
        "Keeps every unique ID from every uploaded file, filling shared columns automatically.",
        "outer",
    ),
    (
        "enrich",
        "Keep only IDs from the starting file (add matches from others)",
        "Keeps every row from the starting file and attaches matching columns from the other files.",
        "left",
    ),
    (
        "matched_only",
        "Keep only IDs present in every file",
        "Keeps only rows whose ID appears in all uploaded files.",
        "inner",
    ),
]

MERGE_MODE_BY_CODE: dict[str, tuple[str, str, str]] = {
    code: (label, help_text, how) for code, label, help_text, how in MERGE_MODES
}
MERGE_MODE_BY_LABEL: dict[str, str] = {
    label: code for code, label, _help, _how in MERGE_MODES
}
UNIFIED_MODE_BY_LABEL: dict[str, str] = {
    label: code for code, label, _help, _how in UNIFIED_MERGE_MODES
}

_COMMON_ID_TOKENS = {
    "id",
    "acc",
    "accession",
    "protein",
    "gene",
    "sample",
    "key",
    "name",
    "uniprot",
    "entry",
}


@dataclass
class MergeResult:
    """Container for merge output and summary metrics."""

    df: pd.DataFrame
    total_main_rows: int
    matched_rows: int
    unmatched_rows: int
    match_rate_pct: float
    duplicate_lookup_keys: int
    dropped_duplicate_cols: list[str] = field(default_factory=list)
    match_status: pd.Series = field(default_factory=lambda: pd.Series(dtype="object"))


def _unwrap_gz(raw_bytes: bytes, filename: str) -> tuple[bytes, str, bool]:
    """Decompress .gz payloads and return (bytes, inner_filename, was_gz)."""
    lower = filename.lower()
    if lower.endswith(".gz"):
        inner_name = filename[:-3]
        return gzip.decompress(raw_bytes), inner_name, True
    return raw_bytes, filename, False


def _extension(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def list_excel_sheets(raw_bytes: bytes, filename: str) -> list[str]:
    """Return Excel sheet names for .xlsx/.xls files, or [] for other formats.

    For .xlsx, reads xl/workbook.xml directly from the ZIP container so large
    workbooks do not need to be fully parsed just to list their sheet names.
    """
    payload, inner_name, _ = _unwrap_gz(raw_bytes, filename)
    ext = _extension(inner_name)
    if ext not in ("xlsx", "xls"):
        return []
    if ext == "xlsx":
        try:
            with zipfile.ZipFile(BytesIO(payload)) as zf:
                if "xl/workbook.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("xl/workbook.xml"))
                    names = [
                        el.attrib["name"]
                        for el in root.iter()
                        if el.tag.endswith("}sheet") or el.tag == "sheet"
                        if "name" in el.attrib
                    ]
                    if names:
                        return names
        except Exception:
            pass
    excel = pd.ExcelFile(BytesIO(payload))
    return list(excel.sheet_names)


def detect_encoding(raw_bytes: bytes) -> str:
    """Detect a workable text encoding, preferring UTF-8 with BOM handling."""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            raw_bytes.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def detect_delimiter(text_sample: str, filename: str = "") -> str:
    """Auto-detect delimiter for CSV/TSV/TXT files."""
    if _extension(filename) == "tsv":
        return "\t"

    lines = [ln for ln in text_sample.splitlines()[:20] if ln.strip()]
    if not lines:
        return ","

    sample = "\n".join(lines)
    candidates = [",", "\t", ";", "|"]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(candidates))
        if dialect.delimiter in candidates:
            return dialect.delimiter
    except csv.Error:
        pass

    # Fallback: pick delimiter with highest consistent column count > 1
    best_delim = ","
    best_score = (0, 0)
    for delim in candidates:
        counts = [len(ln.split(delim)) for ln in lines[:10]]
        if max(counts) <= 1:
            continue
        consistent = sum(1 for c in counts if c == counts[0])
        score = (consistent, counts[0])
        if score > best_score:
            best_score = score
            best_delim = delim
    return best_delim


def parse_fasta_bytes(raw_bytes: bytes, encoding: str | None = None) -> pd.DataFrame:
    """Parse FASTA bytes into a structured DataFrame with UniProt-aware fields."""
    enc = encoding or detect_encoding(raw_bytes)
    text = raw_bytes.decode(enc, errors="replace")
    records: list[dict[str, Any]] = []

    for rec in SeqIO.parse(StringIO(text), "fasta"):
        parts = rec.id.split("|") if "|" in rec.id else []
        if len(parts) >= 2 and parts[1].strip():
            accession = parts[1].strip()
        else:
            accession = rec.id.strip()

        entry_name = parts[2].strip() if len(parts) >= 3 else ""

        desc = rec.description.strip()
        # Strip leading record id from description to isolate protein name + tags
        desc_body = desc[len(rec.id) :].strip() if desc.startswith(rec.id) else desc
        protein_name = re.split(r"\s+[A-Z]{2}=", desc_body, maxsplit=1)[0].strip()

        gene_match = re.search(r"\bGN=([^\s]+)", desc)
        os_match = re.search(r"\bOS=(.+?)(?=\s+[A-Z]{2}=|$)", desc)

        records.append(
            {
                "accession": accession,
                "entry_name": entry_name,
                "protein_name": protein_name,
                "gene_name": gene_match.group(1).strip() if gene_match else "",
                "organism": os_match.group(1).strip() if os_match else "",
                "description": desc,
                "sequence": str(rec.seq),
                "seq_length": len(rec.seq),
            }
        )

    if not records:
        return pd.DataFrame(columns=["accession", "description", "sequence", "seq_length"])

    df = pd.DataFrame(records)
    # Keep UniProt-specific columns only when at least one record has a non-empty value
    for optional_col in ("entry_name", "protein_name", "gene_name", "organism"):
        if optional_col in df.columns and not (df[optional_col].astype(str).str.strip() != "").any():
            df = df.drop(columns=[optional_col])
    return df


def _read_xlsx_fast(
    payload: bytes,
    sheet_name: str | int = 0,
    header_row: int = 0,
) -> pd.DataFrame:
    """Fast streaming .xlsx reader using openpyxl read_only + reset_dimensions."""
    wb = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[sheet_name]] if isinstance(sheet_name, int) else wb[sheet_name]
        # Proteome Discoverer and similar tools emit <dimension ref="A1:A1"/>
        ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        for _ in range(header_row):
            next(rows_iter, None)
        header = next(rows_iter, None)
        if header is None:
            return pd.DataFrame()

        cols: list[str] = []
        seen: dict[str, int] = {}
        for idx, h in enumerate(header):
            name = f"Unnamed: {idx}" if h is None or str(h).strip() == "" else str(h)
            if name in seen:
                seen[name] += 1
                name = f"{name}.{seen[name]}"
            else:
                seen[name] = 0
            cols.append(name)

        n_cols = len(cols)
        data: list[tuple[Any, ...]] = []
        for r in rows_iter:
            if any(v is not None for v in r):
                if len(r) < n_cols:
                    r = r + (None,) * (n_cols - len(r))
                elif len(r) > n_cols:
                    r = r[:n_cols]
                data.append(r)
        return pd.DataFrame(data, columns=cols)
    finally:
        wb.close()


def load_file_bytes(
    raw_bytes: bytes,
    filename: str,
    delimiter: str | None = None,
    header_row: int = 0,
    encoding: str | None = None,
    sheet_name: str | int = 0,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Load any supported file format from bytes into a DataFrame and metadata dict."""
    payload, inner_name, was_gz = _unwrap_gz(raw_bytes, filename)
    ext = _extension(inner_name)
    meta: dict[str, Any] = {
        "filename": filename,
        "format": ext or "unknown",
        "compressed": was_gz,
        "encoding": None,
        "delimiter": None,
        "sheet_name": None,
    }

    if ext in ("fasta", "fa", "faa"):
        enc = encoding or detect_encoding(payload)
        df = parse_fasta_bytes(payload, encoding=enc)
        meta["encoding"] = enc
    elif ext == "xlsx":
        try:
            df = _read_xlsx_fast(payload, sheet_name=sheet_name, header_row=header_row)
        except Exception:
            df = pd.read_excel(BytesIO(payload), sheet_name=sheet_name, header=header_row)
        meta["sheet_name"] = sheet_name
    elif ext == "xls":
        df = pd.read_excel(BytesIO(payload), sheet_name=sheet_name, header=header_row)
        meta["sheet_name"] = sheet_name
    elif ext == "json":
        enc = encoding or detect_encoding(payload)
        text = payload.decode(enc)
        try:
            df = pd.read_json(StringIO(text))
        except ValueError:
            df = pd.read_json(StringIO(text), lines=True)
        meta["encoding"] = enc
    elif ext == "parquet":
        df = pd.read_parquet(BytesIO(payload))
    elif ext in ("csv", "tsv", "txt"):
        enc = encoding or detect_encoding(payload)
        sample_text = payload[:65536].decode(enc, errors="replace")
        delim = delimiter if delimiter is not None else detect_delimiter(sample_text, inner_name)
        df = pd.read_csv(
            BytesIO(payload),
            sep=delim,
            header=header_row,
            encoding=enc,
            engine="python" if len(delim) > 1 else "c",
        )
        meta["encoding"] = enc
        meta["delimiter"] = delim
    else:
        raise ValueError(f"Unsupported file format: .{ext or 'unknown'}")

    df = df.dropna(how="all").reset_index(drop=True)
    meta["rows"] = len(df)
    meta["columns"] = len(df.columns)
    return df, meta


def normalize_key_series(
    series: pd.Series,
    ignore_case: bool = True,
    trim_spaces: bool = True,
) -> pd.Series:
    """Normalize join keys (clean .0 float artifacts, whitespace, and casing)."""
    out = pd.Series(pd.NA, index=series.index, dtype="object")
    mask = series.notna()
    if not mask.any():
        return out

    vals = series[mask].astype(str)
    if trim_spaces:
        vals = vals.str.strip()
    # Convert float-like integers (e.g. "12345.0") to "12345" only when dots exist
    if vals.str.contains(".", regex=False).any():
        vals = vals.str.replace(r"^([-+]?\d+)\.0+$", r"\1", regex=True)
    if ignore_case:
        vals = vals.str.lower()

    non_empty = vals != ""
    vals = vals.where(non_empty, pd.NA)
    out.loc[mask] = vals
    return out


def _name_similarity_bonus(col_a: str, col_b: str) -> float:
    a = col_a.lower().strip()
    b = col_b.lower().strip()
    if a == b:
        return 0.15
    tokens_a = set(re.split(r"[_\-\s.]+", a)) - {""}
    tokens_b = set(re.split(r"[_\-\s.]+", b)) - {""}
    shared = tokens_a & tokens_b
    if shared:
        return 0.08 + (0.03 if shared & _COMMON_ID_TOKENS else 0.0)
    if (tokens_a & _COMMON_ID_TOKENS) and (tokens_b & _COMMON_ID_TOKENS):
        return 0.03
    return 0.0


def _id_column_bonus(col_a: str, col_b: str) -> float:
    tokens_a = set(re.split(r"[_\-\s.]+", col_a.lower().strip())) - {""}
    tokens_b = set(re.split(r"[_\-\s.]+", col_b.lower().strip())) - {""}
    has_a = bool(tokens_a & _COMMON_ID_TOKENS)
    has_b = bool(tokens_b & _COMMON_ID_TOKENS)
    if has_a and has_b:
        return 0.35
    if has_a or has_b:
        return 0.12
    return 0.0


def suggest_key_pair(
    main_df: pd.DataFrame,
    lookup_df: pd.DataFrame,
    sample_size: int = 500,
) -> tuple[str | None, str | None, int, float]:
    """Auto-suggest the best matching (main_col, lookup_col, overlap_count, overlap_pct)."""
    if main_df.empty or lookup_df.empty:
        return (
            main_df.columns[0] if len(main_df.columns) else None,
            lookup_df.columns[0] if len(lookup_df.columns) else None,
            0,
            0.0,
        )

    def _summarize_cols(df: pd.DataFrame) -> dict[str, tuple[set[str], float, float]]:
        stats: dict[str, tuple[set[str], float, float]] = {}
        for col in df.columns:
            norm = normalize_key_series(df[col].dropna().head(sample_size)).dropna()
            if norm.empty:
                stats[col] = (set(), 0.0, 0.0)
                continue
            vals = set(norm.tolist())
            uniq_ratio = len(vals) / len(norm)
            avg_len = sum(len(v) for v in vals) / len(vals)
            stats[col] = (vals, uniq_ratio, avg_len)
        return stats

    main_stats = _summarize_cols(main_df)
    lookup_stats = _summarize_cols(lookup_df)

    best_score = -1.0
    best_pair: tuple[str | None, str | None, int, float] = (
        main_df.columns[0],
        lookup_df.columns[0],
        0,
        0.0,
    )

    for m_col, (m_vals, uniq_m, avg_len_m) in main_stats.items():
        if not m_vals:
            continue
        for l_col, (l_vals, uniq_l, avg_len_l) in lookup_stats.items():
            if not l_vals:
                continue
            overlap = len(m_vals & l_vals)
            if overlap == 0 and any(";" in v for v in m_vals):
                split_vals = {part.strip() for v in m_vals for part in v.split(";") if part.strip()}
                overlap = len(split_vals & l_vals)

            pct = (overlap / len(m_vals)) * 100.0
            name_bonus = _name_similarity_bonus(str(m_col), str(l_col))
            id_bonus = _id_column_bonus(str(m_col), str(l_col))
            if overlap > 0:
                overlap_ratio = overlap / len(m_vals)
                avg_uniq = 0.5 * (uniq_m + uniq_l)
                effective_overlap = overlap_ratio * (0.25 + 0.75 * avg_uniq)
                if len(m_vals) <= 1 or len(l_vals) <= 1:
                    effective_overlap *= 0.05
                long_text_penalty = -0.15 if (avg_len_m > 40 or avg_len_l > 40) else 0.0
                score = effective_overlap + name_bonus + id_bonus + long_text_penalty
            else:
                score = (name_bonus + id_bonus) * 0.1

            if score > best_score:
                best_score = score
                best_pair = (str(m_col), str(l_col), overlap, round(pct, 1))

    return best_pair


def _prepare_lookup_df(
    lookup_df: pd.DataFrame,
    lookup_key: str,
    lookup_cols: list[str] | None,
    duplicate_key_strategy: str,
    ignore_case: bool,
    trim_spaces: bool,
) -> tuple[pd.DataFrame, int, list[str]]:
    """Select lookup columns, compute normalized key, and handle duplicate lookup keys."""
    selected = list(lookup_df.columns) if lookup_cols is None else list(lookup_cols)
    if lookup_key not in selected:
        selected = [lookup_key] + selected
    # Preserve order and deduplicate column list
    selected = list(dict.fromkeys(selected))

    work = lookup_df[selected].copy()
    work["_merge_key_norm"] = normalize_key_series(
        work[lookup_key], ignore_case=ignore_case, trim_spaces=trim_spaces
    )
    work = work[work["_merge_key_norm"].notna()].copy()

    dup_count = int(work["_merge_key_norm"].duplicated().sum())

    if dup_count > 0 and duplicate_key_strategy == "first":
        work = work.drop_duplicates(subset=["_merge_key_norm"], keep="first")
    elif dup_count > 0 and duplicate_key_strategy == "combine":
        agg_cols = [c for c in work.columns if c != "_merge_key_norm"]

        def _join_unique(vals: pd.Series) -> Any:
            seen: list[str] = []
            for v in vals.dropna():
                s = str(v).strip()
                if s and s not in seen:
                    seen.append(s)
            return "; ".join(seen) if seen else pd.NA

        work = work.groupby("_merge_key_norm", as_index=False, sort=False)[agg_cols].agg(_join_unique)

    return work, dup_count, selected


def _merge_semicolon_keys(
    left_df: pd.DataFrame,
    right_df: pd.DataFrame,
    main_key: str,
    lookup_key: str,
    mode: str,
    ignore_case: bool,
    trim_spaces: bool,
) -> pd.DataFrame:
    """Match semicolon-separated IDs in main_key against deduplicated lookup rows."""
    dedup_right = right_df.drop_duplicates(subset=["_merge_key_norm"], keep="first")
    lookup_map = dedup_right.set_index("_merge_key_norm").to_dict(orient="index")
    value_cols = [c for c in dedup_right.columns if c != "_merge_key_norm"]

    added_rows: list[dict[str, Any]] = []
    indicators: list[str] = []

    for norm_val in left_df["_merge_key_norm"]:
        if pd.isna(norm_val):
            added_rows.append({c: pd.NA for c in value_cols})
            indicators.append("left_only")
            continue

        tokens = [t.strip() for t in str(norm_val).split(";") if t.strip()]
        hits = [lookup_map[t] for t in tokens if t in lookup_map]
        if not hits:
            added_rows.append({c: pd.NA for c in value_cols})
            indicators.append("left_only")
            continue

        row_dict: dict[str, Any] = {}
        for c in value_cols:
            vals: list[str] = []
            for h in hits:
                v = h.get(c)
                if pd.notna(v):
                    s = str(v).strip()
                    if s and s not in vals:
                        vals.append(s)
            row_dict[c] = "; ".join(vals) if vals else pd.NA
        added_rows.append(row_dict)
        indicators.append("both")

    added_df = pd.DataFrame(added_rows, index=left_df.index)
    # Rename colliding columns with _added so downstream duplicate handling is uniform
    rename_map = {c: f"{c}_added" for c in added_df.columns if c in left_df.columns}
    added_df = added_df.rename(columns=rename_map)

    merged = pd.concat([left_df.reset_index(drop=True), added_df.reset_index(drop=True)], axis=1)
    merged["_merge_ind"] = indicators
    if mode == "matched_only":
        merged = merged[merged["_merge_ind"] == "both"].reset_index(drop=True)
    return merged


def merge_tables(
    main_df: pd.DataFrame,
    lookup_df: pd.DataFrame,
    main_key: str,
    lookup_key: str,
    mode: str = "enrich",
    lookup_cols: list[str] | None = None,
    remove_duplicate_cols: bool = True,
    fill_missing: bool = True,
    duplicate_key_strategy: str = "first",
    ignore_case: bool = True,
    trim_spaces: bool = True,
    split_semicolon: bool = False,
) -> MergeResult:
    """Merge lookup_df details into main_df with plain-English modes and duplicate cleanup."""
    if mode not in MERGE_MODE_BY_CODE:
        raise ValueError(f"Unknown merge mode: {mode}")

    _label, _help, pandas_how = MERGE_MODE_BY_CODE[mode]
    left_df = main_df.copy()
    left_df["_merge_key_norm"] = normalize_key_series(
        left_df[main_key], ignore_case=ignore_case, trim_spaces=trim_spaces
    )

    right_df, dup_count, _selected = _prepare_lookup_df(
        lookup_df=lookup_df,
        lookup_key=lookup_key,
        lookup_cols=lookup_cols,
        duplicate_key_strategy=duplicate_key_strategy,
        ignore_case=ignore_case,
        trim_spaces=trim_spaces,
    )

    if split_semicolon and mode in ("enrich", "matched_only"):
        merged = _merge_semicolon_keys(
            left_df=left_df,
            right_df=right_df,
            main_key=main_key,
            lookup_key=lookup_key,
            mode=mode,
            ignore_case=ignore_case,
            trim_spaces=trim_spaces,
        )
    else:
        merged = pd.merge(
            left_df,
            right_df,
            on="_merge_key_norm",
            how=pandas_how,
            suffixes=("", "_added"),
            indicator="_merge_ind",
        )

    # Clean up redundant join key when column names differ or collide
    dropped_dups: list[str] = []
    if main_key != lookup_key and lookup_key in merged.columns:
        if mode in ("combine_all", "keep_lookup"):
            merged[main_key] = merged[main_key].combine_first(merged[lookup_key])
        merged = merged.drop(columns=[lookup_key])
    elif main_key == lookup_key and f"{lookup_key}_added" in merged.columns:
        key_added = f"{lookup_key}_added"
        if mode in ("combine_all", "keep_lookup"):
            merged[main_key] = merged[main_key].combine_first(merged[key_added])
        merged = merged.drop(columns=[key_added])

    # Handle duplicate columns (same column name in both files)
    added_dup_cols = [c for c in merged.columns if c.endswith("_added")]
    if remove_duplicate_cols:
        for dup_col in added_dup_cols:
            base_col = dup_col[: -len("_added")]
            if base_col in merged.columns and fill_missing:
                # Treat empty strings as missing when filling
                base_series = merged[base_col].replace("", pd.NA)
                merged[base_col] = base_series.combine_first(merged[dup_col])
            merged = merged.drop(columns=[dup_col])
            dropped_dups.append(base_col)

    status_map = {
        "both": "Matched",
        "left_only": "Only in main",
        "right_only": "Only in added",
    }
    match_status = merged["_merge_ind"].astype(str).map(status_map).fillna("Unknown")

    total_main = len(main_df)
    matched_count = int((merged["_merge_ind"] == "both").sum())
    unmatched_count = int((merged["_merge_ind"] != "both").sum())
    denom = total_main if mode in ("enrich", "matched_only") else len(merged)
    match_rate = round((matched_count / denom) * 100.0, 1) if denom > 0 else 0.0

    clean_df = merged.drop(columns=["_merge_key_norm", "_merge_ind"], errors="ignore").reset_index(
        drop=True
    )
    match_status = match_status.reset_index(drop=True)

    return MergeResult(
        df=clean_df,
        total_main_rows=total_main,
        matched_rows=matched_count,
        unmatched_rows=unmatched_count,
        match_rate_pct=match_rate,
        duplicate_lookup_keys=dup_count,
        dropped_duplicate_cols=dropped_dups,
        match_status=match_status,
    )


@dataclass
class MergeStepSummary:
    """Per-file summary when sequentially merging multiple tables."""

    filename: str
    left_key: str
    right_key: str
    matched_rows: int
    unmatched_rows: int
    match_rate_pct: float
    duplicate_lookup_keys: int
    dropped_duplicate_cols: list[str] = field(default_factory=list)


@dataclass
class MultiMergeResult:
    """Container for sequential multi-file merge output and per-file summaries."""

    df: pd.DataFrame
    base_filename: str
    total_base_rows: int
    final_rows: int
    steps: list[MergeStepSummary] = field(default_factory=list)
    all_dropped_duplicate_cols: list[str] = field(default_factory=list)
    match_status: pd.Series = field(default_factory=lambda: pd.Series(dtype="object"))


_LABEL_DELIMS = set("_- .")


def unique_file_labels(filenames: list[str], shorten: bool = False) -> list[str]:
    """Return unique short column-suffix labels derived from filenames.

    When shorten=True and 2+ files share a long common prefix or suffix (>= 6 chars),
    strips the shared portion on token boundaries (falling back to full stems if
    shortening would create empty or colliding names).
    """
    full_stems = [clean_output_stem(name) for name in filenames]
    stems = list(full_stems)

    if shorten and len(stems) >= 2:
        # Longest common prefix across all stems
        min_len = min(len(s) for s in stems)
        prefix_len = 0
        while prefix_len < min_len and all(s[prefix_len] == stems[0][prefix_len] for s in stems):
            prefix_len += 1
        # Snap back to last delimiter so tokens/numbers aren't cut mid-word
        if prefix_len < min_len:
            snap = prefix_len
            while snap > 0 and stems[0][snap - 1] not in _LABEL_DELIMS:
                snap -= 1
            prefix_len = snap
        if prefix_len >= 6:
            trimmed = [s[prefix_len:] for s in stems]
        else:
            trimmed = list(stems)

        # Longest common suffix across remaining stems
        min_len_s = min(len(s) for s in trimmed)
        suffix_len = 0
        while suffix_len < min_len_s and all(
            s[len(s) - 1 - suffix_len] == trimmed[0][len(trimmed[0]) - 1 - suffix_len]
            for s in trimmed
        ):
            suffix_len += 1
        # Snap forward to first delimiter
        if suffix_len < min_len_s:
            snap = suffix_len
            while snap > 0 and trimmed[0][len(trimmed[0]) - snap] not in _LABEL_DELIMS:
                snap -= 1
            suffix_len = snap
        if suffix_len >= 6:
            trimmed = [s[:-suffix_len] if suffix_len > 0 else s for s in trimmed]

        trimmed = [s.strip("_- .") for s in trimmed]
        # Only accept shortened stems if non-empty and uniqueness is preserved
        if all(trimmed) and len(set(trimmed)) == len(set(full_stems)):
            stems = trimmed

    counts: dict[str, int] = {}
    labels: list[str] = []
    for stem in stems:
        seen = counts.get(stem, 0) + 1
        counts[stem] = seen
        labels.append(stem if seen == 1 else f"{stem}_{seen}")
    return labels


def _unique_file_labels(filenames: list[str], shorten: bool = False) -> list[str]:
    """Backwards-compatible alias for unique_file_labels."""
    return unique_file_labels(filenames, shorten=shorten)


def classify_shared_columns(
    tables: list[tuple[str, pd.DataFrame]],
    key_overrides: dict[str, tuple[str, str]] | None = None,
    agreement_threshold: float = 0.85,
    sample_size: int = 1000,
    ignore_case: bool = True,
    trim_spaces: bool = True,
) -> tuple[list[str], list[str], dict[str, float]]:
    """Classify shared non-key columns as identical across files vs. differing per file."""
    if len(tables) < 2:
        return [], [], {}

    overrides = key_overrides or {}
    base_name, base_df = tables[0]
    table_keys: list[str] = []
    base_key: str | None = None

    for idx, (fname, fdf) in enumerate(tables[1:], start=1):
        override = overrides.get(fname)
        if override is not None and override[0] in base_df.columns and override[1] in fdf.columns:
            lk, rk = override
        else:
            s_left, s_right, _ov, _pct = suggest_key_pair(base_df, fdf)
            lk = s_left or (str(base_df.columns[0]) if len(base_df.columns) else "")
            rk = s_right or (str(fdf.columns[0]) if len(fdf.columns) else "")
        if idx == 1:
            base_key = lk
        table_keys.append(rk)

    all_keys = [base_key or ""] + table_keys

    # Find all non-key columns appearing in 2+ tables (preserving first-seen order)
    col_appearances: dict[str, list[int]] = {}
    for idx, (_fname, fdf) in enumerate(tables):
        join_key = all_keys[idx]
        for col in fdf.columns:
            if col == join_key:
                continue
            col_appearances.setdefault(str(col), []).append(idx)

    shared_cols = [col for col, idxs in col_appearances.items() if len(idxs) >= 2]
    if not shared_cols:
        return [], [], {}

    # Precompute deduplicated normalized key Index -> row position per table ONCE
    key_pos_maps: list[pd.Series] = []
    for idx, (_fname, fdf) in enumerate(tables):
        key_col = all_keys[idx]
        if key_col not in fdf.columns or fdf.empty:
            key_pos_maps.append(pd.Series(dtype="int64"))
            continue
        nk = normalize_key_series(fdf[key_col], ignore_case=ignore_case, trim_spaces=trim_spaces)
        valid_mask = nk.notna()
        nk_valid = nk[valid_mask]
        pos_arr = np.flatnonzero(valid_mask.to_numpy())
        dedup_mask = ~nk_valid.duplicated(keep="first").to_numpy()
        key_pos_maps.append(
            pd.Series(pos_arr[dedup_mask], index=pd.Index(nk_valid.to_numpy()[dedup_mask]))
        )

    # Cache aligned integer row positions per (ref_idx, other_idx) pair
    pair_positions: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {}

    def _get_pair_pos(ref_idx: int, oth_idx: int) -> tuple[np.ndarray, np.ndarray]:
        pair_key = (ref_idx, oth_idx)
        if pair_key not in pair_positions:
            m1 = key_pos_maps[ref_idx]
            m2 = key_pos_maps[oth_idx]
            if m1.empty or m2.empty:
                empty = np.empty(0, dtype=np.int64)
                pair_positions[pair_key] = (empty, empty)
            else:
                common = m1.index.intersection(m2.index)[:sample_size]
                if len(common) == 0:
                    empty = np.empty(0, dtype=np.int64)
                    pair_positions[pair_key] = (empty, empty)
                else:
                    p1 = m1.loc[common].to_numpy(dtype=np.int64, copy=False)
                    p2 = m2.loc[common].to_numpy(dtype=np.int64, copy=False)
                    pair_positions[pair_key] = (p1, p2)
        return pair_positions[pair_key]

    shared_same_cols: list[str] = []
    shared_diff_cols: list[str] = []
    agreement_pct: dict[str, float] = {}

    for col in shared_cols:
        idxs = col_appearances[col]
        ref_idx = idxs[0]
        ref_series = tables[ref_idx][1][col]

        total_compared = 0
        total_equal = 0

        for other_idx in idxs[1:]:
            p1, p2 = _get_pair_pos(ref_idx, other_idx)
            if len(p1) == 0:
                continue
            s1 = ref_series.iloc[p1]
            s2 = tables[other_idx][1][col].iloc[p2]
            both_valid = s1.notna().to_numpy() & s2.notna().to_numpy()
            if not both_valid.any():
                continue
            v1 = s1.iloc[both_valid]
            v2 = s2.iloc[both_valid]
            n_cmp = len(v1)
            if pd.api.types.is_numeric_dtype(v1) and pd.api.types.is_numeric_dtype(v2):
                a1 = v1.to_numpy(dtype=float, na_value=np.nan)
                a2 = v2.to_numpy(dtype=float, na_value=np.nan)
                eq_count = int(np.isclose(a1, a2, rtol=1e-9, atol=1e-9).sum())
            else:
                t1 = v1.astype(str).str.strip()
                t2 = v2.astype(str).str.strip()
                if t1.str.contains(".", regex=False).any():
                    t1 = t1.str.replace(r"^([-+]?\d+)\.0+$", r"\1", regex=True)
                if t2.str.contains(".", regex=False).any():
                    t2 = t2.str.replace(r"^([-+]?\d+)\.0+$", r"\1", regex=True)
                eq_count = int((t1.to_numpy() == t2.to_numpy()).sum())
            total_equal += eq_count
            total_compared += n_cmp

        agreement = (total_equal / total_compared) if total_compared > 0 else 1.0
        pct = round(agreement * 100.0, 1)
        agreement_pct[col] = pct
        if agreement >= agreement_threshold:
            shared_same_cols.append(col)
        else:
            shared_diff_cols.append(col)

    return shared_same_cols, shared_diff_cols, agreement_pct


def reorder_merged_columns(
    df: pd.DataFrame,
    shared_col_order: list[str] | None = None,
    per_file_col_order: list[str] | None = None,
    file_labels: list[str] | None = None,
    group_by: str = "metric",
) -> pd.DataFrame:
    """Reorder columns instantaneously without re-running the merge.

    - Non-per-file columns appear first; any columns listed in shared_col_order
      follow that exact sequence.
    - Per-file columns matching "{col} ({lbl})" are ordered either grouped by
      "metric" (default) or grouped by "file".
    - Any remaining columns are appended at the end so nothing is dropped.
    """
    if df.empty and len(df.columns) == 0:
        return df

    existing = list(df.columns)
    existing_set = set(existing)
    pf_cols = list(dict.fromkeys(per_file_col_order or []))
    labels = list(dict.fromkeys(file_labels or []))
    shared_order = [c for c in dict.fromkeys(shared_col_order or []) if c in existing_set]

    per_file_ordered: list[str] = []
    per_file_set: set[str] = set()
    if pf_cols and labels:
        if group_by == "file":
            pairs = ((col, lbl) for lbl in labels for col in pf_cols)
        else:
            pairs = ((col, lbl) for col in pf_cols for lbl in labels)
        for col, lbl in pairs:
            cname = f"{col} ({lbl})"
            if cname in existing_set and cname not in per_file_set:
                per_file_ordered.append(cname)
                per_file_set.add(cname)

    non_pf = [c for c in existing if c not in per_file_set]
    shared_set = set(shared_order)
    # Place non-shared/key columns first in their original relative position,
    # then splice shared_order in the user's exact dragged order.
    leading = [c for c in non_pf if c not in shared_set]
    ordered_shared = [c for c in shared_order if c not in per_file_set]

    # Try to preserve natural table position by inserting shared cols where the
    # first shared col originally appeared in non_pf.
    if ordered_shared:
        first_pos = next((i for i, c in enumerate(non_pf) if c in shared_set), len(non_pf))
        prefix = [c for c in non_pf[:first_pos] if c not in shared_set]
        suffix = [c for c in non_pf[first_pos:] if c not in shared_set]
        front = prefix + ordered_shared + suffix
    else:
        front = leading

    final_cols = front + per_file_ordered
    final_set = set(final_cols)
    if len(final_cols) < len(existing):
        final_cols.extend(c for c in existing if c not in final_set)

    if final_cols == existing:
        return df
    return df[final_cols]


def merge_multiple_tables(
    tables: list[tuple[str, pd.DataFrame]],
    key_overrides: dict[str, tuple[str, str]] | None = None,
    mode: str = "enrich",
    remove_duplicate_cols: bool = True,
    fill_missing: bool = True,
    duplicate_key_strategy: str = "first",
    ignore_case: bool = True,
    trim_spaces: bool = True,
    split_semicolon: bool = False,
    per_file_cols: list[str] | None = None,
    group_per_file_cols: bool = True,
    shorten_file_labels: bool = False,
) -> MultiMergeResult:
    """Sequentially merge 2+ tables into one combined DataFrame using auto-detected or overridden keys."""
    if len(tables) < 2:
        raise ValueError("At least 2 tables are required to merge.")

    overrides = key_overrides or {}
    file_labels = unique_file_labels([name for name, _df in tables], shorten=shorten_file_labels)
    per_file_list = list(dict.fromkeys(per_file_cols or []))
    per_file_set = set(per_file_list)

    # Resolve join keys against original (unrenamed) column names first
    resolved_steps: list[tuple[str, str]] = []
    base_orig_df = tables[0][1]
    base_join_key: str | None = None
    for idx, (next_name, next_df) in enumerate(tables[1:], start=1):
        override = overrides.get(next_name)
        if (
            override is not None
            and override[0] in base_orig_df.columns
            and override[1] in next_df.columns
        ):
            left_key, right_key = override
        else:
            s_left, s_right, _ov, _pct = suggest_key_pair(base_orig_df, next_df)
            left_key = s_left or str(base_orig_df.columns[0])
            right_key = s_right or str(next_df.columns[0])
        if idx == 1:
            base_join_key = left_key
        resolved_steps.append((left_key, right_key))

    # Prepare renamed copies when keeping selected columns separately per file
    prepared_tables: list[tuple[str, pd.DataFrame]] = []
    if per_file_set:
        for idx, (fname, fdf) in enumerate(tables):
            own_key = base_join_key if idx == 0 else resolved_steps[idx - 1][1]
            lbl = file_labels[idx]
            rename_map = {
                c: f"{c} ({lbl})"
                for c in fdf.columns
                if c in per_file_set and c != own_key
            }
            prepared_tables.append((fname, fdf.rename(columns=rename_map) if rename_map else fdf))
    else:
        prepared_tables = list(tables)

    base_name, current_df = prepared_tables[0]
    total_base_rows = len(current_df)
    steps: list[MergeStepSummary] = []
    all_dropped: list[str] = []
    last_status = pd.Series("Matched", index=current_df.index, dtype="object")

    for step_idx, (next_name, next_df) in enumerate(prepared_tables[1:]):
        override = overrides.get(next_name)
        if (
            override is not None
            and override[0] in current_df.columns
            and override[1] in next_df.columns
        ):
            left_key, right_key = override
        else:
            rk_candidate = resolved_steps[step_idx][1]
            lk_candidate = base_join_key if base_join_key in current_df.columns else resolved_steps[step_idx][0]
            if lk_candidate in current_df.columns and rk_candidate in next_df.columns:
                left_key, right_key = lk_candidate, rk_candidate
            else:
                s_left, s_right, _ov, _pct = suggest_key_pair(current_df, next_df)
                left_key = s_left or str(current_df.columns[0])
                right_key = s_right or str(next_df.columns[0])

        step_res = merge_tables(
            main_df=current_df,
            lookup_df=next_df,
            main_key=left_key,
            lookup_key=right_key,
            mode=mode,
            lookup_cols=None,
            remove_duplicate_cols=remove_duplicate_cols,
            fill_missing=fill_missing,
            duplicate_key_strategy=duplicate_key_strategy,
            ignore_case=ignore_case,
            trim_spaces=trim_spaces,
            split_semicolon=split_semicolon,
        )
        steps.append(
            MergeStepSummary(
                filename=next_name,
                left_key=left_key,
                right_key=right_key,
                matched_rows=step_res.matched_rows,
                unmatched_rows=step_res.unmatched_rows,
                match_rate_pct=step_res.match_rate_pct,
                duplicate_lookup_keys=step_res.duplicate_lookup_keys,
                dropped_duplicate_cols=step_res.dropped_duplicate_cols,
            )
        )
        for col in step_res.dropped_duplicate_cols:
            if col not in all_dropped:
                all_dropped.append(col)
        current_df = step_res.df
        last_status = step_res.match_status

    # Group per-file columns cleanly by metric after shared columns
    if per_file_list and group_per_file_cols:
        grouped_cols: list[str] = []
        grouped_set: set[str] = set()
        for col in per_file_list:
            for lbl in file_labels:
                cname = f"{col} ({lbl})"
                if cname in current_df.columns and cname not in grouped_set:
                    grouped_cols.append(cname)
                    grouped_set.add(cname)

        shared_first = [c for c in current_df.columns if c not in grouped_set]
        final_order = shared_first + grouped_cols
        if len(final_order) < len(current_df.columns):
            final_order.extend(c for c in current_df.columns if c not in set(final_order))
        current_df = current_df[final_order]

    return MultiMergeResult(
        df=current_df,
        base_filename=base_name,
        total_base_rows=total_base_rows,
        final_rows=len(current_df),
        steps=steps,
        all_dropped_duplicate_cols=all_dropped,
        match_status=last_status,
    )


def stack_tables(
    dfs: dict[str, pd.DataFrame],
    add_source_col: bool = True,
    drop_exact_duplicates: bool = False,
) -> pd.DataFrame:
    """Stack multiple DataFrames vertically, aligning columns by name."""
    frames: list[pd.DataFrame] = []
    for name, df in dfs.items():
        if df is None or df.empty:
            continue
        part = df.copy()
        if add_source_col:
            part.insert(0, "source_file", name)
        frames.append(part)

    if not frames:
        return pd.DataFrame()

    combined = pd.concat(frames, ignore_index=True, sort=False)
    if drop_exact_duplicates:
        subset = [c for c in combined.columns if c != "source_file"]
        combined = combined.drop_duplicates(subset=subset or None, keep="first").reset_index(
            drop=True
        )
    return combined


def clean_output_stem(filename: str) -> str:
    """Return a clean base filename without .gz or table extensions."""
    name = filename
    if name.lower().endswith(".gz"):
        name = name[:-3]
    return Path(name).stem


def to_excel_bytes(df: pd.DataFrame) -> bytes:
    """Serialize DataFrame to .xlsx bytes using streaming openpyxl write_only mode."""
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title="Sheet1")
    ws.append([str(c) for c in df.columns])

    if not df.empty:
        cleaned = df.astype(object).where(pd.notna(df), None)
        for row in cleaned.itertuples(index=False, name=None):
            try:
                ws.append(row)
            except ValueError:
                ws.append(tuple(v if isinstance(v, (int, float, str, bool, type(None))) else str(v) for v in row))

    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def to_csv_bytes(df: pd.DataFrame) -> bytes:
    """Serialize DataFrame to UTF-8 CSV bytes."""
    return df.to_csv(index=False).encode("utf-8")


def to_tsv_bytes(df: pd.DataFrame) -> bytes:
    """Serialize DataFrame to UTF-8 TSV bytes."""
    return df.to_csv(index=False, sep="\t").encode("utf-8")


def to_zip_bytes(files: dict[str, bytes]) -> bytes:
    """Bundle {filename: bytes} into an in-memory ZIP archive."""
    output = BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname, data in files.items():
            zf.writestr(fname, data)
    return output.getvalue()
