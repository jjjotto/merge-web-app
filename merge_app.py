"""Universal File Merger — Streamlit web application."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from drag_board import column_organizer_board, sortable_pill_list
from merge_core import (
    MERGE_MODE_BY_LABEL,
    MERGE_MODES,
    MergeResult,
    MultiMergeResult,
    SUPPORTED_EXTENSIONS,
    UNIFIED_MERGE_MODES,
    UNIFIED_MODE_BY_LABEL,
    classify_shared_columns,
    clean_output_stem,
    list_excel_sheets,
    load_file_bytes,
    merge_multiple_tables,
    merge_tables,
    reorder_merged_columns,
    stack_tables,
    suggest_key_pair,
    to_csv_bytes,
    to_excel_bytes,
    to_tsv_bytes,
    to_zip_bytes,
    unique_file_labels,
)

APP_DIR = Path(__file__).parent
FAST_PREVIEW_THRESHOLD = 25_000
PREVIEW_SAMPLE_ROWS = 2_000

st.set_page_config(layout="wide", page_title="Universal File Merger")


def _file_uid(uploaded_file: Any) -> tuple[str, str, int]:
    fid = str(getattr(uploaded_file, "file_id", uploaded_file.name))
    size = int(getattr(uploaded_file, "size", 0))
    return (fid, uploaded_file.name, size)


def _get_sheet_names(uploaded_file: Any) -> list[str]:
    cache: dict[tuple[str, str, int], list[str]] = st.session_state.setdefault("_sheet_cache", {})
    key = _file_uid(uploaded_file)
    if key not in cache:
        cache[key] = list_excel_sheets(uploaded_file.getvalue(), uploaded_file.name)
    return cache[key]


def _get_loaded_file(
    uploaded_file: Any,
    delimiter: str | None,
    header_row: int,
    encoding: str | None,
    sheet_name: str | int,
) -> tuple[pd.DataFrame, dict[str, Any], tuple[Any, ...]] | None:
    cache: dict[tuple[Any, ...], tuple[pd.DataFrame, dict[str, Any]]] = st.session_state.setdefault(
        "_file_cache", {}
    )
    uid = _file_uid(uploaded_file)
    key = (*uid, delimiter, header_row, encoding, sheet_name)
    if key not in cache:
        try:
            df, meta = load_file_bytes(
                raw_bytes=uploaded_file.getvalue(),
                filename=uploaded_file.name,
                delimiter=delimiter,
                header_row=header_row,
                encoding=encoding,
                sheet_name=sheet_name,
            )
            cache[key] = (df, meta)
        except Exception as exc:
            st.error(f"Could not read `{uploaded_file.name}`: {exc}")
            return None
    df, meta = cache[key]
    return df, meta, key


def _read_uploaded(
    uploaded_file: Any,
    delimiter: str | None,
    header_row: int,
    encoding: str | None,
    sheet_key: str,
) -> tuple[pd.DataFrame, dict[str, Any], tuple[Any, ...]] | None:
    sheets = _get_sheet_names(uploaded_file)
    sheet_name: str | int = 0
    if len(sheets) > 1:
        sheet_name = st.selectbox(
            f"Sheet in {uploaded_file.name}",
            options=sheets,
            key=sheet_key,
        )
    return _get_loaded_file(uploaded_file, delimiter, header_row, encoding, sheet_name)


def _prune_caches(active_uids: set[tuple[str, str, int]]) -> None:
    """Drop cached DataFrames for files that are no longer uploaded."""
    sheet_cache = st.session_state.get("_sheet_cache")
    if isinstance(sheet_cache, dict):
        for k in list(sheet_cache.keys()):
            if k not in active_uids:
                del sheet_cache[k]

    file_cache = st.session_state.get("_file_cache")
    if isinstance(file_cache, dict):
        for k in list(file_cache.keys()):
            if k[:3] not in active_uids:
                del file_cache[k]


def _serialize_df(df: pd.DataFrame, fmt: str) -> tuple[bytes, str, str]:
    if fmt == "Excel (.xlsx)":
        return (
            to_excel_bytes(df),
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    if fmt == "TSV (.tsv)":
        return to_tsv_bytes(df), "tsv", "text/tab-separated-values"
    return to_csv_bytes(df), "csv", "text/csv"


def _render_lazy_download(
    stem: str,
    key_prefix: str,
    build_df_fn: Any,
    cache_signature: Any,
) -> None:
    """Render format selector + Prepare download button so no bytes are built eagerly."""
    dl_cache: dict[str, tuple[Any, bytes, str, str]] = st.session_state.setdefault("_dl_cache", {})
    c1, c2 = st.columns([1.2, 1])
    with c1:
        fmt = st.selectbox(
            "Download format",
            options=["Excel (.xlsx)", "CSV (.csv)", "TSV (.tsv)"],
            index=0,
            key=f"{key_prefix}_fmt",
        )
    sig = (cache_signature, fmt)
    with c2:
        st.write("")
        if st.button("Prepare download", key=f"{key_prefix}_prep", width="stretch"):
            with st.spinner("Preparing full download..."):
                df_full = build_df_fn()
                data, ext, mime = _serialize_df(df_full, fmt)
                dl_cache[key_prefix] = (sig, data, ext, mime)

    cached = dl_cache.get(key_prefix)
    if cached is not None and cached[0] == sig:
        _sig, data, ext, mime = cached
        st.download_button(
            f"Download {stem}.{ext}",
            data=data,
            file_name=f"{stem}.{ext}",
            mime=mime,
            key=f"{key_prefix}_dl_btn",
            width="stretch",
        )


def _cached_merge(
    main_df: pd.DataFrame,
    lookup_df: pd.DataFrame,
    main_cache_key: Any,
    lookup_cache_key: Any,
    merge_params: dict[str, Any],
    is_preview: bool,
) -> MergeResult:
    merge_cache: dict[tuple[Any, ...], MergeResult] = st.session_state.setdefault(
        "_merge_cache", {}
    )
    param_key = tuple(
        (k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(merge_params.items())
    )
    key = (main_cache_key, lookup_cache_key, param_key, is_preview)
    if key not in merge_cache:
        if len(merge_cache) >= 24:
            merge_cache.clear()
        src_df = main_df.head(PREVIEW_SAMPLE_ROWS) if is_preview else main_df
        merge_cache[key] = merge_tables(main_df=src_df, lookup_df=lookup_df, **merge_params)
    return merge_cache[key]


def _cached_multi_merge(
    entries: list[tuple[str, pd.DataFrame, Any]],
    key_overrides: dict[str, tuple[str, str]],
    merge_params: dict[str, Any],
    is_preview: bool,
) -> MultiMergeResult:
    cache: dict[tuple[Any, ...], MultiMergeResult] = st.session_state.setdefault(
        "_multi_merge_cache", {}
    )
    file_keys = tuple((name, ckey) for name, _df, ckey in entries)
    override_key = tuple(sorted(key_overrides.items()))
    param_key = tuple(
        (k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(merge_params.items())
    )
    cache_key = (file_keys, override_key, param_key, is_preview)
    if cache_key not in cache:
        if len(cache) >= 24:
            cache.clear()
        tables: list[tuple[str, pd.DataFrame]] = []
        for idx, (name, df, _ckey) in enumerate(entries):
            if idx == 0 and is_preview:
                tables.append((name, df.head(PREVIEW_SAMPLE_ROWS)))
            else:
                tables.append((name, df))
        cache[cache_key] = merge_multiple_tables(
            tables=tables,
            key_overrides=key_overrides,
            **merge_params,
        )
    return cache[cache_key]


def _render_matching_options(key_prefix: str) -> tuple[bool, bool, bool, bool, str]:
    remove_dup_cols = True
    fill_missing = True
    ignore_case = True
    split_semicolon = False
    dup_strategy = "first"

    with st.expander("Matching & duplicate options (optional)", expanded=False):
        o1, o2 = st.columns(2)
        with o1:
            remove_dup_cols = st.checkbox(
                "Remove duplicate columns automatically",
                value=True,
                help="Avoids creating duplicate `_added` columns when files share a column name.",
                key=f"{key_prefix}_dedup_cols",
            )
            fill_missing = st.checkbox(
                "Fill blank cells in shared columns from other files",
                value=True,
                disabled=not remove_dup_cols,
                key=f"{key_prefix}_fill_missing",
            )
            ignore_case = st.checkbox(
                "Ignore capitalization & extra spaces when matching",
                value=True,
                key=f"{key_prefix}_ignore_case",
            )
        with o2:
            split_semicolon = st.checkbox(
                "Match semicolon-separated IDs (e.g. P00001;P00002)",
                value=False,
                key=f"{key_prefix}_semi",
            )
            dup_choice = st.radio(
                "If a file has duplicate IDs:",
                options=[
                    "Keep first match",
                    "Combine values with '; '",
                    "Keep all matches (adds extra rows)",
                ],
                index=0,
                key=f"{key_prefix}_dup_strat",
            )
            dup_strategy = {
                "Keep first match": "first",
                "Combine values with '; '": "combine",
                "Keep all matches (adds extra rows)": "expand",
            }[dup_choice]

    return remove_dup_cols, fill_missing, ignore_case, split_semicolon, dup_strategy


def _render_unified_merge(
    custom_delim: str | None,
    header_row: int,
    custom_enc: str | None,
) -> None:
    st.subheader("1. Upload your files")
    uploads = st.file_uploader(
        "Upload 2 or more files to merge into one (Excel, CSV, TSV, TXT, FASTA, JSON, Parquet, GZ)",
        type=SUPPORTED_EXTENSIONS,
        accept_multiple_files=True,
        key="unified_uploads",
    )

    entries: list[tuple[str, pd.DataFrame, Any]] = []
    if uploads:
        st.session_state["use_sample_files"] = False
        _prune_caches({_file_uid(u) for u in uploads})
        for i, up in enumerate(uploads):
            res = _read_uploaded(up, custom_delim, header_row, custom_enc, f"uni_sheet_{i}")
            if res is not None:
                entries.append((up.name, res[0], res[2]))
    elif st.session_state.get("use_sample_files"):
        sample_csv = APP_DIR / "Sample_data.csv"
        sample_fasta = APP_DIR / "Sample.fasta"
        if sample_csv.exists() and sample_fasta.exists():
            sc_df, _ = load_file_bytes(sample_csv.read_bytes(), "Sample_data.csv")
            sf_df, _ = load_file_bytes(sample_fasta.read_bytes(), "Sample.fasta")
            entries = [
                ("Sample_data.csv", sc_df, ("sample", "Sample_data.csv")),
                ("Sample.fasta", sf_df, ("sample", "Sample.fasta")),
            ]
            st.success("Loaded built-in sample files (`Sample_data.csv` + `Sample.fasta`).")

    if len(entries) < 2:
        if len(entries) == 1:
            st.info("Upload at least one more file above to merge them together.")
        else:
            st.info(
                "Drop 2 or more files above to combine them into one file — "
                "or click **Try with sample files** at the top."
            )
        return

    st.divider()
    st.subheader("2. Merged result")

    file_names = [name for name, _df, _k in entries]
    entry_by_name = {name: entry for name, entry in zip(file_names, entries)}
    mode_labels = [label for _code, label, _help, _how in UNIFIED_MERGE_MODES]

    # Drag-and-drop file order (first file is the starting file & sets left-to-right column order)
    ordered_names = sortable_pill_list(
        items=file_names,
        key="uni_file_order",
        label="File order (drag to reorder — first file is the starting file)",
        badge_first="Start",
        help_text="Sets the starting file and left-to-right order of per-file columns",
    )
    ordered_entries = [entry_by_name[n] for n in ordered_names]

    # Read any previously selected per-step key overrides from session_state
    key_overrides: dict[str, tuple[str, str]] = {}
    for step_idx, (fname, _df, _k) in enumerate(ordered_entries[1:]):
        lk = st.session_state.get(f"uni_lkey_{step_idx}_{fname}")
        rk = st.session_state.get(f"uni_rkey_{step_idx}_{fname}")
        if lk and rk:
            key_overrides[fname] = (lk, rk)

    # Auto-classify shared columns as identical vs. differing per file (cached per unordered file set)
    file_set_key = tuple(sorted((name, ckey) for name, _df, ckey in entries))
    override_sig = tuple(sorted(key_overrides.items()))
    col_class_cache: dict[
        tuple[Any, ...], tuple[list[str], list[str], dict[str, float]]
    ] = st.session_state.setdefault("_col_class_cache", {})
    cc_key = (file_set_key, override_sig)
    if cc_key not in col_class_cache:
        if len(col_class_cache) >= 24:
            col_class_cache.clear()
        col_class_cache[cc_key] = classify_shared_columns(
            tables=[(name, df) for name, df, _k in ordered_entries],
            key_overrides=key_overrides,
        )
    shared_same_cols, shared_diff_cols, agreement_pct = col_class_cache[cc_key]

    combine_all_label = UNIFIED_MERGE_MODES[0][1]
    default_mode_label = UNIFIED_MERGE_MODES[1][1]

    if st.session_state.get("_uni_last_file_sig") != file_set_key:
        st.session_state["_uni_last_file_sig"] = file_set_key
        st.session_state["_uni_board_gen"] = st.session_state.get("_uni_board_gen", 0) + 1
        st.session_state["uni_mode"] = (
            combine_all_label if shared_diff_cols else default_mode_label
        )
    elif st.session_state.get("uni_mode") not in mode_labels:
        st.session_state["uni_mode"] = default_mode_label

    mode_label = st.selectbox(
        "How to combine rows",
        options=mode_labels,
        key="uni_mode",
    )
    mode_code = UNIFIED_MODE_BY_LABEL[mode_label]

    board_gen = st.session_state.get("_uni_board_gen", 0)
    ordered_shared_cols: list[str] = list(shared_same_cols)
    selected_per_file_cols: list[str] = list(shared_diff_cols)
    group_by = "metric"
    shorten_labels = True

    if shared_same_cols or shared_diff_cols:
        ordered_shared_cols, selected_per_file_cols = column_organizer_board(
            shared_cols=shared_same_cols,
            per_file_cols=shared_diff_cols,
            agreement_pct=agreement_pct,
            key=f"uni_col_board_{board_gen}",
        )
        if selected_per_file_cols:
            opt1, opt2 = st.columns([1.2, 1.8])
            with opt1:
                group_choice = st.radio(
                    "Group per-file columns by",
                    options=["Metric", "File"],
                    horizontal=True,
                    key="uni_group_by",
                )
                group_by = "metric" if group_choice == "Metric" else "file"
            with opt2:
                st.write("")
                shorten_labels = st.checkbox(
                    "Shorten common filename prefixes/suffixes in headers",
                    value=True,
                    key="uni_shorten_labels",
                )

    remove_dup_cols, fill_missing, ignore_case, split_semicolon, dup_strategy = (
        _render_matching_options("uni")
    )

    # Decouple column ordering from the cached merge so dragging pills is instant (< 1 ms)
    merge_params: dict[str, Any] = {
        "mode": mode_code,
        "remove_duplicate_cols": remove_dup_cols,
        "fill_missing": fill_missing,
        "duplicate_key_strategy": dup_strategy,
        "ignore_case": ignore_case,
        "trim_spaces": True,
        "split_semicolon": split_semicolon,
        "per_file_cols": sorted(selected_per_file_cols),
        "group_per_file_cols": False,
        "shorten_file_labels": shorten_labels,
    }

    base_df = ordered_entries[0][1]
    is_large = len(base_df) > FAST_PREVIEW_THRESHOLD
    preview_res = _cached_multi_merge(
        entries=ordered_entries,
        key_overrides=key_overrides,
        merge_params=merge_params,
        is_preview=is_large,
    )

    file_labels = unique_file_labels(
        [name for name, _df, _k in ordered_entries], shorten=shorten_labels
    )
    ordered_preview_df = reorder_merged_columns(
        preview_res.df,
        shared_col_order=ordered_shared_cols,
        per_file_col_order=selected_per_file_cols,
        file_labels=file_labels,
        group_by=group_by,
    )

    # Show compact per-step auto-match breakdown
    step_notes = [
        f"`{s.filename}` (`{s.left_key}` ↔ `{s.right_key}`, {s.matched_rows:,} matched / {s.match_rate_pct:.1f}%)"
        for s in preview_res.steps
    ]
    st.caption("Auto-matched: " + " • ".join(step_notes))

    if is_large:
        st.caption(
            f"Fast preview mode: showing stats & preview for the first "
            f"{PREVIEW_SAMPLE_ROWS:,} of {len(base_df):,} rows. "
            "The full dataset is merged when you prepare your download."
        )

    last_step = preview_res.steps[-1]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Files merged", f"{len(ordered_entries)}")
    m2.metric("Output rows" + (" (preview)" if is_large else ""), f"{preview_res.final_rows:,}")
    m3.metric("Output columns", f"{len(preview_res.df.columns):,}")
    m4.metric("Match rate", f"{last_step.match_rate_pct:.1f}%")

    info_notes: list[str] = []
    if preview_res.all_dropped_duplicate_cols:
        info_notes.append(
            "Removed duplicate columns: "
            + ", ".join(f"`{c}`" for c in preview_res.all_dropped_duplicate_cols)
        )
    dup_steps = [s for s in preview_res.steps if s.duplicate_lookup_keys > 0]
    if dup_steps:
        info_notes.append(
            "Duplicate IDs found in "
            + ", ".join(f"`{s.filename}` ({s.duplicate_lookup_keys})" for s in dup_steps)
            + f" (handled via **{dup_strategy}**)."
        )
    if info_notes:
        st.info(" • ".join(info_notes))

    # Optional per-file match column override expander
    with st.expander("Match columns per file (auto-detected — adjust if needed)", expanded=False):
        available_cols = list(base_df.columns)
        for step_idx, ((fname, fdf, _k), step_sum) in enumerate(
            zip(ordered_entries[1:], preview_res.steps)
        ):
            r_cols = list(fdf.columns)
            l_idx = available_cols.index(step_sum.left_key) if step_sum.left_key in available_cols else 0
            r_idx = r_cols.index(step_sum.right_key) if step_sum.right_key in r_cols else 0
            kc1, kc2 = st.columns(2)
            with kc1:
                st.selectbox(
                    f"Existing column to match with `{fname}`",
                    options=available_cols,
                    index=l_idx,
                    key=f"uni_lkey_{step_idx}_{fname}",
                )
            with kc2:
                st.selectbox(
                    f"Match column in `{fname}`",
                    options=r_cols,
                    index=r_idx,
                    key=f"uni_rkey_{step_idx}_{fname}",
                )
            for c in r_cols:
                if c not in available_cols and c != step_sum.right_key:
                    available_cols.append(c)

    preview_out_df = ordered_preview_df
    drop_cols: list[str] = []
    custom_col_order: list[str] | None = None
    renames: dict[str, str] = {}
    with st.expander("Reorder, drop, or rename final columns (optional)", expanded=False):
        drop_cols = st.multiselect(
            "Drop columns from final output",
            options=list(preview_out_df.columns),
            default=[],
            key="uni_drop_final",
        )
        if drop_cols:
            preview_out_df = preview_out_df.drop(columns=drop_cols)
        if st.checkbox("Reorder final columns (drag and drop)", key="uni_reorder_toggle"):
            cols_before_order = list(preview_out_df.columns)
            custom_col_order = sortable_pill_list(
                items=cols_before_order,
                key="uni_final_col_order",
                label="Drag columns into your desired output order",
            )
            if custom_col_order != cols_before_order:
                preview_out_df = preview_out_df[custom_col_order]
        if st.checkbox("Rename columns", key="uni_rename_toggle"):
            for col in preview_out_df.columns:
                new_col = st.text_input(
                    f"Rename `{col}`",
                    value=col,
                    key=f"uni_rename_{col}",
                )
                if new_col.strip() and new_col != col:
                    renames[col] = new_col.strip()
            if renames:
                preview_out_df = preview_out_df.rename(columns=renames)

    filter_choice = st.radio(
        "Preview rows",
        options=["All rows", "Matched only", "Unmatched only"],
        horizontal=True,
        key="uni_filter",
    )
    filtered_df = preview_out_df
    if filter_choice == "Matched only":
        filtered_df = preview_out_df[preview_res.match_status == "Matched"]
    elif filter_choice == "Unmatched only":
        filtered_df = preview_out_df[preview_res.match_status != "Matched"]

    st.dataframe(filtered_df.head(100), width="stretch")
    if len(filtered_df) > 100:
        st.caption(f"Showing first 100 of {len(filtered_df):,} preview rows.")

    def _build_full_output() -> pd.DataFrame:
        full_res = _cached_multi_merge(
            entries=ordered_entries,
            key_overrides=key_overrides,
            merge_params=merge_params,
            is_preview=False,
        )
        df_final = reorder_merged_columns(
            full_res.df,
            shared_col_order=ordered_shared_cols,
            per_file_col_order=selected_per_file_cols,
            file_labels=file_labels,
            group_by=group_by,
        )
        if drop_cols:
            df_final = df_final.drop(columns=[c for c in drop_cols if c in df_final.columns])
        if custom_col_order:
            valid_order = [c for c in custom_col_order if c in df_final.columns]
            valid_order.extend(c for c in df_final.columns if c not in set(valid_order))
            df_final = df_final[valid_order]
        if renames:
            df_final = df_final.rename(columns=renames)
        return df_final

    dl_sig = (
        tuple((n, k) for n, _d, k in ordered_entries),
        tuple(sorted(key_overrides.items())),
        tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(merge_params.items())),
        tuple(ordered_shared_cols),
        tuple(selected_per_file_cols),
        group_by,
        shorten_labels,
        tuple(drop_cols),
        tuple(custom_col_order) if custom_col_order else (),
        tuple(sorted(renames.items())),
    )
    _render_lazy_download(
        stem="merged_files",
        key_prefix="uni_dl",
        build_df_fn=_build_full_output,
        cache_signature=dl_sig,
    )


def _render_single_annotation(
    tname: str,
    tdf: pd.DataFrame,
    main_cache_key: Any,
    lookup_name: str,
    lookup_df: pd.DataFrame,
    lookup_cache_key: Any,
    idx: int,
) -> dict[str, Any] | None:
    if tdf.empty:
        st.warning(f"`{tname}` has no rows.")
        return None

    suggest_cache: dict[tuple[Any, Any], tuple[str | None, str | None, int, float]] = (
        st.session_state.setdefault("_suggest_cache", {})
    )
    skey = (main_cache_key, lookup_cache_key)
    if skey not in suggest_cache:
        suggest_cache[skey] = suggest_key_pair(tdf, lookup_df)
    suggested_main, suggested_lookup, overlap_count, overlap_pct = suggest_cache[skey]

    main_cols = list(tdf.columns)
    lookup_cols = list(lookup_df.columns)

    main_default_idx = main_cols.index(suggested_main) if suggested_main in main_cols else 0
    lookup_default_idx = lookup_cols.index(suggested_lookup) if suggested_lookup in lookup_cols else 0
    mode_labels = [label for _code, label, _help, _how in MERGE_MODES]

    c1, c2, c3 = st.columns([1, 1, 1.5])
    with c1:
        main_key = st.selectbox(
            f"Match column in {tname}",
            options=main_cols,
            index=main_default_idx,
            key=f"main_key_{idx}_{tname}",
        )
    with c2:
        lookup_key = st.selectbox(
            f"Match column in {lookup_name}",
            options=lookup_cols,
            index=lookup_default_idx,
            key=f"lookup_key_{idx}_{tname}",
        )
    with c3:
        mode_label = st.selectbox(
            "How to combine rows",
            options=mode_labels,
            index=0,
            key=f"mode_{idx}_{tname}",
        )

    mode_code = MERGE_MODE_BY_LABEL[mode_label]

    if overlap_count > 0:
        st.caption(
            f"Auto-matched `{suggested_main}` ↔ `{suggested_lookup}` "
            f"({overlap_count} overlapping sample values, ~{overlap_pct}%)."
        )

    remove_dup_cols, fill_missing, ignore_case, split_semicolon, dup_strategy = (
        _render_matching_options(f"ann_{idx}_{tname}")
    )

    selected_lookup_cols: list[str] | None = None
    with st.expander("Customize annotation columns (optional)", expanded=False):
        selected_lookup_cols = st.multiselect(
            f"Columns to bring in from {lookup_name}",
            options=lookup_cols,
            default=lookup_cols,
            key=f"keep_lookup_{idx}_{tname}",
        )

    merge_params: dict[str, Any] = {
        "main_key": main_key,
        "lookup_key": lookup_key,
        "mode": mode_code,
        "lookup_cols": selected_lookup_cols,
        "remove_duplicate_cols": remove_dup_cols,
        "fill_missing": fill_missing,
        "duplicate_key_strategy": dup_strategy,
        "ignore_case": ignore_case,
        "trim_spaces": True,
        "split_semicolon": split_semicolon,
    }

    is_large = len(tdf) > FAST_PREVIEW_THRESHOLD
    preview_res = _cached_merge(
        main_df=tdf,
        lookup_df=lookup_df,
        main_cache_key=main_cache_key,
        lookup_cache_key=lookup_cache_key,
        merge_params=merge_params,
        is_preview=is_large,
    )

    if is_large:
        st.caption(
            f"Fast preview mode: showing stats & preview for the first "
            f"{PREVIEW_SAMPLE_ROWS:,} of {len(tdf):,} rows. "
            "The full dataset is merged when you prepare your download."
        )

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Input rows (total)", f"{len(tdf):,}")
    m2.metric("Matched (preview)" if is_large else "Matched", f"{preview_res.matched_rows:,}")
    m3.metric("Unmatched (preview)" if is_large else "Unmatched", f"{preview_res.unmatched_rows:,}")
    m4.metric("Match rate", f"{preview_res.match_rate_pct:.1f}%")

    notes: list[str] = []
    if preview_res.dropped_duplicate_cols:
        notes.append(
            "Removed duplicate columns: "
            + ", ".join(f"`{c}`" for c in preview_res.dropped_duplicate_cols)
        )
    if preview_res.duplicate_lookup_keys > 0:
        notes.append(
            f"Found {preview_res.duplicate_lookup_keys} duplicate ID(s) in `{lookup_name}` "
            f"(handled via **{dup_strategy}**)."
        )
    if notes:
        st.info(" • ".join(notes))

    preview_out_df = preview_res.df
    drop_cols: list[str] = []
    custom_col_order: list[str] | None = None
    renames: dict[str, str] = {}
    with st.expander("Reorder, drop, or rename final columns (optional)", expanded=False):
        drop_cols = st.multiselect(
            "Drop columns from final output",
            options=list(preview_out_df.columns),
            default=[],
            key=f"drop_final_{idx}_{tname}",
        )
        if drop_cols:
            preview_out_df = preview_out_df.drop(columns=drop_cols)
        if st.checkbox("Reorder final columns (drag and drop)", key=f"reorder_toggle_{idx}_{tname}"):
            cols_before_order = list(preview_out_df.columns)
            custom_col_order = sortable_pill_list(
                items=cols_before_order,
                key=f"final_col_order_{idx}_{tname}",
                label="Drag columns into your desired output order",
            )
            if custom_col_order != cols_before_order:
                preview_out_df = preview_out_df[custom_col_order]
        if st.checkbox("Rename columns", key=f"rename_toggle_{idx}_{tname}"):
            for col in preview_out_df.columns:
                new_col = st.text_input(
                    f"Rename `{col}`",
                    value=col,
                    key=f"rename_{idx}_{tname}_{col}",
                )
                if new_col.strip() and new_col != col:
                    renames[col] = new_col.strip()
            if renames:
                preview_out_df = preview_out_df.rename(columns=renames)

    filter_choice = st.radio(
        "Preview rows",
        options=["All rows", "Matched only", "Unmatched only"],
        horizontal=True,
        key=f"filter_{idx}_{tname}",
    )
    filtered_df = preview_out_df
    if filter_choice == "Matched only":
        filtered_df = preview_out_df[preview_res.match_status == "Matched"]
    elif filter_choice == "Unmatched only":
        filtered_df = preview_out_df[preview_res.match_status != "Matched"]

    st.dataframe(filtered_df.head(100), width="stretch")
    if len(filtered_df) > 100:
        st.caption(f"Showing first 100 of {len(filtered_df):,} preview rows.")

    def _build_full_output() -> pd.DataFrame:
        full_res = _cached_merge(
            main_df=tdf,
            lookup_df=lookup_df,
            main_cache_key=main_cache_key,
            lookup_cache_key=lookup_cache_key,
            merge_params=merge_params,
            is_preview=False,
        )
        df_final = full_res.df
        if drop_cols:
            df_final = df_final.drop(columns=[c for c in drop_cols if c in df_final.columns])
        if custom_col_order:
            valid_order = [c for c in custom_col_order if c in df_final.columns]
            valid_order.extend(c for c in df_final.columns if c not in set(valid_order))
            df_final = df_final[valid_order]
        if renames:
            df_final = df_final.rename(columns=renames)
        return df_final

    stem = f"annotated_{clean_output_stem(tname)}"
    dl_sig = (
        main_cache_key,
        lookup_cache_key,
        tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(merge_params.items())),
        tuple(drop_cols),
        tuple(custom_col_order) if custom_col_order else (),
        tuple(sorted(renames.items())),
    )
    _render_lazy_download(
        stem=stem,
        key_prefix=f"dl_{idx}_{tname}",
        build_df_fn=_build_full_output,
        cache_signature=dl_sig,
    )
    return {
        "name": tname,
        "build_fn": _build_full_output,
        "sig": dl_sig,
    }


def _render_annotate_workflow(
    custom_delim: str | None,
    header_row: int,
    custom_enc: str | None,
) -> None:
    st.subheader("1. Upload files to annotate")
    up_left, up_right = st.columns(2)

    with up_left:
        main_uploads = st.file_uploader(
            "File(s) to annotate (each gets its own output)",
            type=SUPPORTED_EXTENSIONS,
            accept_multiple_files=True,
            key="main_uploads",
        )
    with up_right:
        lookup_upload = st.file_uploader(
            "Annotation / reference file (e.g. FASTA or lookup table)",
            type=SUPPORTED_EXTENSIONS,
            accept_multiple_files=False,
            key="lookup_upload",
        )

    main_entries: list[tuple[str, pd.DataFrame, Any]] = []
    lookup_name: str | None = None
    lookup_df: pd.DataFrame | None = None
    lookup_cache_key: Any = None

    if main_uploads and lookup_upload:
        st.session_state["use_sample_files"] = False
        active_uids = {_file_uid(u) for u in main_uploads} | {_file_uid(lookup_upload)}
        _prune_caches(active_uids)

        with up_left:
            for i, up in enumerate(main_uploads):
                res = _read_uploaded(up, custom_delim, header_row, custom_enc, f"main_sheet_{i}")
                if res is not None:
                    main_entries.append((up.name, res[0], res[2]))
        with up_right:
            res = _read_uploaded(
                lookup_upload, custom_delim, header_row, custom_enc, "lookup_sheet"
            )
            if res is not None:
                lookup_name = lookup_upload.name
                lookup_df = res[0]
                lookup_cache_key = res[2]
    elif st.session_state.get("use_sample_files"):
        sample_csv = APP_DIR / "Sample_data.csv"
        sample_fasta = APP_DIR / "Sample.fasta"
        if sample_csv.exists() and sample_fasta.exists():
            sc_df, _ = load_file_bytes(sample_csv.read_bytes(), "Sample_data.csv")
            sf_df, _ = load_file_bytes(sample_fasta.read_bytes(), "Sample.fasta")
            main_entries.append(("Sample_data.csv", sc_df, ("sample", "Sample_data.csv")))
            lookup_name = "Sample.fasta"
            lookup_df = sf_df
            lookup_cache_key = ("sample", "Sample.fasta")
            st.success("Loaded built-in sample files (`Sample_data.csv` + `Sample.fasta`).")

    if not main_entries or lookup_df is None or lookup_name is None:
        st.info(
            "Upload your file(s) to annotate on the left and your annotation/reference file on the right "
            "— or click **Try with sample files** above."
        )
        return

    st.divider()
    st.subheader("2. Annotated result")

    export_jobs: list[dict[str, Any]] = []
    if len(main_entries) == 1:
        tname, tdf, mkey = main_entries[0]
        job = _render_single_annotation(
            tname, tdf, mkey, lookup_name, lookup_df, lookup_cache_key, idx=0
        )
        if job is not None:
            export_jobs.append(job)
    else:
        tabs = st.tabs([name for name, _df, _k in main_entries])
        for idx, (tab, (tname, tdf, mkey)) in enumerate(zip(tabs, main_entries)):
            with tab:
                job = _render_single_annotation(
                    tname, tdf, mkey, lookup_name, lookup_df, lookup_cache_key, idx=idx
                )
                if job is not None:
                    export_jobs.append(job)

    if len(export_jobs) > 1:
        st.divider()
        st.subheader("Download all annotated files as ZIP")
        zip_cache: dict[str, tuple[Any, bytes]] = st.session_state.setdefault("_zip_cache", {})
        all_sig = tuple(j["sig"] for j in export_jobs)
        z1, z2 = st.columns(2)

        with z1:
            if st.button("Prepare Excel ZIP", key="prep_zip_xlsx", width="stretch"):
                with st.spinner("Building Excel ZIP..."):
                    zip_cache["xlsx"] = (
                        all_sig,
                        to_zip_bytes(
                            {
                                f"annotated_{clean_output_stem(j['name'])}.xlsx": to_excel_bytes(
                                    j["build_fn"]()
                                )
                                for j in export_jobs
                            }
                        ),
                    )
            cached_xlsx = zip_cache.get("xlsx")
            if cached_xlsx is not None and cached_xlsx[0] == all_sig:
                st.download_button(
                    "Download all as Excel (.zip)",
                    data=cached_xlsx[1],
                    file_name="annotated_excel_files.zip",
                    mime="application/zip",
                    key="dl_zip_xlsx",
                    width="stretch",
                )

        with z2:
            if st.button("Prepare CSV ZIP", key="prep_zip_csv", width="stretch"):
                with st.spinner("Building CSV ZIP..."):
                    zip_cache["csv"] = (
                        all_sig,
                        to_zip_bytes(
                            {
                                f"annotated_{clean_output_stem(j['name'])}.csv": to_csv_bytes(
                                    j["build_fn"]()
                                )
                                for j in export_jobs
                            }
                        ),
                    )
            cached_csv = zip_cache.get("csv")
            if cached_csv is not None and cached_csv[0] == all_sig:
                st.download_button(
                    "Download all as CSV (.zip)",
                    data=cached_csv[1],
                    file_name="annotated_csv_files.zip",
                    mime="application/zip",
                    key="dl_zip_csv",
                    width="stretch",
                )


def main() -> None:
    head_col, btn_col = st.columns([4, 1])
    with head_col:
        st.title("Universal File Merger")
        st.caption(
            "Combine Excel, CSV, TSV, TXT, FASTA, JSON, or Parquet files in seconds — "
            "automatic matching, plain-English options, and duplicate columns removed by default."
        )
    with btn_col:
        st.write("")
        if st.button("Try with sample files", width="stretch"):
            st.session_state["use_sample_files"] = True

    workflow = st.radio(
        "What would you like to do?",
        options=[
            "Add matching columns to file (default)",
            "Annotate File(s)",
            "Stack files together (combine rows)",
        ],
        horizontal=True,
    )

    with st.expander("Advanced file reading options (optional)", expanded=False):
        a1, a2, a3 = st.columns(3)
        with a1:
            delim_choice = st.selectbox(
                "Delimiter (CSV/TXT)",
                options=["Auto-detect", "Comma (,)", "Tab (\\t)", "Semicolon (;)", "Pipe (|)"],
                index=0,
            )
            custom_delim = {
                "Auto-detect": None,
                "Comma (,)": ",",
                "Tab (\\t)": "\t",
                "Semicolon (;)": ";",
                "Pipe (|)": "|",
            }[delim_choice]
        with a2:
            header_row = int(
                st.number_input("Header row (0 = first row)", min_value=0, value=0, step=1)
            )
        with a3:
            enc_choice = st.selectbox(
                "Text encoding",
                options=["Auto-detect", "utf-8", "utf-8-sig", "cp1252", "latin-1"],
                index=0,
            )
            custom_enc = None if enc_choice == "Auto-detect" else enc_choice

    if workflow == "Add matching columns to file (default)":
        _render_unified_merge(custom_delim, header_row, custom_enc)
    elif workflow == "Annotate File(s)":
        _render_annotate_workflow(custom_delim, header_row, custom_enc)
    else:
        st.subheader("1. Upload files to stack")
        stack_uploads = st.file_uploader(
            "Upload 2 or more files (any supported format)",
            type=SUPPORTED_EXTENSIONS,
            accept_multiple_files=True,
            key="stack_uploads",
        )
        if not stack_uploads:
            st.info("Upload two or more files above to combine their rows into one file.")
            return

        _prune_caches({_file_uid(u) for u in stack_uploads})
        loaded_stack: dict[str, pd.DataFrame] = {}
        stack_keys: list[Any] = []
        for i, up in enumerate(stack_uploads):
            res = _read_uploaded(up, custom_delim, header_row, custom_enc, f"stack_sheet_{i}")
            if res is not None:
                loaded_stack[up.name] = res[0]
                stack_keys.append(res[2])

        if not loaded_stack:
            return

        s1, s2 = st.columns(2)
        with s1:
            add_source = st.checkbox("Add a 'source_file' column", value=True)
        with s2:
            drop_dups = st.checkbox("Remove exact duplicate rows", value=False)

        stacked_df = stack_tables(
            loaded_stack,
            add_source_col=add_source,
            drop_exact_duplicates=drop_dups,
        )
        st.metric("Combined rows", f"{len(stacked_df):,}")
        st.dataframe(stacked_df.head(100), width="stretch")
        _render_lazy_download(
            stem="stacked_files",
            key_prefix="stack_dl",
            build_df_fn=lambda: stacked_df,
            cache_signature=(tuple(stack_keys), add_source, drop_dups),
        )


if __name__ == "__main__":
    main()
