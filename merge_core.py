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

# Plain-English merge modes (code, label, help_text, pandas_how)
MERGE_MODES: list[tuple[str, str, str, str]] = [
    (
        "enrich",
        "Keep all rows from my main file and add matching details",
        "Best for enriching a table: every row from your main file stays, with matching info added.",
        "left",
    ),
    (
        "matched_only",
        "Keep only rows found in both files",
        "Drops rows that do not have a match in both files.",
        "inner",
    ),
    (
        "combine_all",
        "Combine everything from both files",
        "Keeps every row from both files, even if a row only appears in one file.",
        "outer",
    ),
    (
        "keep_lookup",
        "Keep all rows from the added file and attach matches from main",
        "Keeps every row from the added file and brings in matching columns from your main file.",
        "right",
    ),
]

MERGE_MODE_BY_CODE: dict[str, tuple[str, str, str]] = {
    code: (label, help_text, how) for code, label, help_text, how in MERGE_MODES
}
MERGE_MODE_BY_LABEL: dict[str, str] = {
    label: code for code, label, _help, _how in MERGE_MODES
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
    elif ext in ("xlsx", "xls"):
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
    # Convert float-like integers (e.g. "12345.0") to "12345"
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

    main_sets: dict[str, set[str]] = {}
    for col in main_df.columns:
        norm = normalize_key_series(main_df[col].dropna().head(sample_size)).dropna()
        main_sets[col] = set(norm.tolist())

    lookup_sets: dict[str, set[str]] = {}
    for col in lookup_df.columns:
        norm = normalize_key_series(lookup_df[col].dropna().head(sample_size)).dropna()
        lookup_sets[col] = set(norm.tolist())

    best_score = -1.0
    best_pair: tuple[str | None, str | None, int, float] = (
        main_df.columns[0],
        lookup_df.columns[0],
        0,
        0.0,
    )

    for m_col, m_vals in main_sets.items():
        if not m_vals:
            continue
        for l_col, l_vals in lookup_sets.items():
            if not l_vals:
                continue
            overlap = len(m_vals & l_vals)
            if overlap == 0 and any(";" in v for v in m_vals):
                split_vals = {part.strip() for v in m_vals for part in v.split(";") if part.strip()}
                overlap = len(split_vals & l_vals)

            pct = (overlap / len(m_vals)) * 100.0
            score = (overlap / len(m_vals)) + _name_similarity_bonus(str(m_col), str(l_col))
            if overlap == 0:
                score = _name_similarity_bonus(str(m_col), str(l_col)) * 0.1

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
) -> MultiMergeResult:
    """Sequentially merge 2+ tables into one combined DataFrame using auto-detected or overridden keys."""
    if len(tables) < 2:
        raise ValueError("At least 2 tables are required to merge.")

    overrides = key_overrides or {}
    base_name, current_df = tables[0]
    total_base_rows = len(current_df)
    steps: list[MergeStepSummary] = []
    all_dropped: list[str] = []
    last_status = pd.Series("Matched", index=current_df.index, dtype="object")

    for next_name, next_df in tables[1:]:
        override = overrides.get(next_name)
        if (
            override is not None
            and override[0] in current_df.columns
            and override[1] in next_df.columns
        ):
            left_key, right_key = override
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
    """Serialize DataFrame to .xlsx bytes."""
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False)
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
