"""Unit tests for merge_core."""

from __future__ import annotations

import gzip
from io import BytesIO
from pathlib import Path
import sys
import zipfile

import pandas as pd
import pytest

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from merge_core import (
    classify_shared_columns,
    clean_output_stem,
    list_excel_sheets,
    load_file_bytes,
    merge_multiple_tables,
    merge_tables,
    normalize_key_series,
    parse_fasta_bytes,
    reorder_merged_columns,
    stack_tables,
    suggest_key_pair,
    to_excel_bytes,
    to_zip_bytes,
    unique_file_labels,
)


def test_sample_files_auto_suggest_and_merge():
    csv_bytes = (REPO_DIR / "Sample_data.csv").read_bytes()
    fasta_bytes = (REPO_DIR / "Sample.fasta").read_bytes()

    main_df, _ = load_file_bytes(csv_bytes, "Sample_data.csv")
    lookup_df, _ = load_file_bytes(fasta_bytes, "Sample.fasta")

    m_col, l_col, overlap, _pct = suggest_key_pair(main_df, lookup_df)
    assert m_col == "protein_accession"
    assert l_col == "accession"
    assert overlap == 2

    res = merge_tables(main_df, lookup_df, main_key=m_col, lookup_key=l_col, mode="enrich")
    assert res.total_main_rows == 3
    assert res.matched_rows == 2
    assert res.unmatched_rows == 1
    assert "accession" not in res.df.columns
    assert "protein_accession" in res.df.columns
    assert list(res.df["gene_name"].dropna()) == ["GENE1", "GENE2"]


def test_fasta_parsing_uniprot_and_generic():
    uniprot = (
        b">sp|P00001|PROT_A Example protein A OS=Homo sapiens GN=GENE1 PE=1 SV=2\n"
        b"MTEYKLV\n"
    )
    df_u = parse_fasta_bytes(uniprot)
    assert df_u.loc[0, "accession"] == "P00001"
    assert df_u.loc[0, "entry_name"] == "PROT_A"
    assert df_u.loc[0, "protein_name"] == "Example protein A"
    assert df_u.loc[0, "gene_name"] == "GENE1"
    assert df_u.loc[0, "organism"] == "Homo sapiens"
    assert df_u.loc[0, "seq_length"] == 7

    generic = b">seq_1 custom header\nACGTACGT\n"
    df_g = parse_fasta_bytes(generic)
    assert df_g.loc[0, "accession"] == "seq_1"
    assert "gene_name" not in df_g.columns
    assert df_g.loc[0, "seq_length"] == 8


def test_merge_modes_and_coalesced_keys():
    main_df = pd.DataFrame({"id": ["A", "B"], "val": [1, 2]})
    lookup_df = pd.DataFrame({"acc": ["B", "C"], "note": ["bee", "see"]})

    enrich = merge_tables(main_df, lookup_df, "id", "acc", mode="enrich")
    assert len(enrich.df) == 2
    assert enrich.matched_rows == 1

    matched = merge_tables(main_df, lookup_df, "id", "acc", mode="matched_only")
    assert len(matched.df) == 1
    assert matched.df.loc[0, "id"] == "B"

    combine = merge_tables(main_df, lookup_df, "id", "acc", mode="combine_all")
    assert len(combine.df) == 3
    assert set(combine.df["id"]) == {"A", "B", "C"}
    assert "acc" not in combine.df.columns

    keep_lookup = merge_tables(main_df, lookup_df, "id", "acc", mode="keep_lookup")
    assert len(keep_lookup.df) == 2
    assert set(keep_lookup.df["id"]) == {"B", "C"}


def test_duplicate_column_removal_and_fill_missing():
    main_df = pd.DataFrame({"id": ["1", "2"], "gene": ["GENE1", None]})
    lookup_df = pd.DataFrame({"id": ["1", "2"], "gene": ["OVERRIDE", "GENE2"], "score": [10, 20]})

    # Default: remove duplicates and fill blanks
    res_fill = merge_tables(main_df, lookup_df, "id", "id", remove_duplicate_cols=True, fill_missing=True)
    assert list(res_fill.df.columns) == ["id", "gene", "score"]
    assert res_fill.df.loc[0, "gene"] == "GENE1"
    assert res_fill.df.loc[1, "gene"] == "GENE2"
    assert res_fill.dropped_duplicate_cols == ["gene"]

    # Remove duplicates without filling blanks
    res_nofill = merge_tables(main_df, lookup_df, "id", "id", remove_duplicate_cols=True, fill_missing=False)
    assert pd.isna(res_nofill.df.loc[1, "gene"])

    # Opt-out: keep duplicate column with _added suffix
    res_keep = merge_tables(main_df, lookup_df, "id", "id", remove_duplicate_cols=False)
    assert "gene_added" in res_keep.df.columns


def test_duplicate_lookup_key_strategies():
    main_df = pd.DataFrame({"id": ["P1"]})
    lookup_df = pd.DataFrame({"id": ["P1", "P1"], "tag": ["alpha", "beta"]})

    res_first = merge_tables(main_df, lookup_df, "id", "id", duplicate_key_strategy="first")
    assert len(res_first.df) == 1
    assert res_first.df.loc[0, "tag"] == "alpha"
    assert res_first.duplicate_lookup_keys == 1

    res_comb = merge_tables(main_df, lookup_df, "id", "id", duplicate_key_strategy="combine")
    assert len(res_comb.df) == 1
    assert res_comb.df.loc[0, "tag"] == "alpha; beta"

    res_exp = merge_tables(main_df, lookup_df, "id", "id", duplicate_key_strategy="expand")
    assert len(res_exp.df) == 2


def test_semicolon_matching_and_normalization():
    s = normalize_key_series(pd.Series([" 123.0 ", "ABC", None]))
    assert s.iloc[0] == "123"
    assert s.iloc[1] == "abc"
    assert pd.isna(s.iloc[2])

    main_df = pd.DataFrame({"proteins": ["P1;P2", "P3"]})
    lookup_df = pd.DataFrame({"acc": ["P1", "P2"], "name": ["Prot1", "Prot2"]})

    res = merge_tables(main_df, lookup_df, "proteins", "acc", split_semicolon=True)
    assert res.matched_rows == 1
    assert res.df.loc[0, "name"] == "Prot1; Prot2"


def test_multiformat_loading_and_stacking():
    df_src = pd.DataFrame({"id": [1, 2], "val": ["a", "b"]})

    # TSV
    tsv_bytes = df_src.to_csv(index=False, sep="\t").encode("utf-8")
    df_tsv, meta_tsv = load_file_bytes(tsv_bytes, "data.tsv")
    assert meta_tsv["delimiter"] == "\t"
    assert len(df_tsv) == 2

    # Semicolon TXT
    txt_bytes = b"id;val\n1;a\n2;b\n"
    df_txt, meta_txt = load_file_bytes(txt_bytes, "data.txt")
    assert meta_txt["delimiter"] == ";"
    assert len(df_txt) == 2

    # Gzipped CSV
    gz_bytes = gzip.compress(df_src.to_csv(index=False).encode("utf-8"))
    df_gz, meta_gz = load_file_bytes(gz_bytes, "data.csv.gz")
    assert meta_gz["compressed"] is True
    assert len(df_gz) == 2
    assert clean_output_stem("data.csv.gz") == "data"

    # Multi-sheet XLSX
    xlsx_buf = BytesIO()
    with pd.ExcelWriter(xlsx_buf, engine="openpyxl") as writer:
        df_src.to_excel(writer, sheet_name="First", index=False)
        df_src.iloc[:1].to_excel(writer, sheet_name="Second", index=False)
    xlsx_bytes = xlsx_buf.getvalue()
    assert list_excel_sheets(xlsx_bytes, "book.xlsx") == ["First", "Second"]
    df_s2, _ = load_file_bytes(xlsx_bytes, "book.xlsx", sheet_name="Second")
    assert len(df_s2) == 1

    # JSON & Parquet
    json_bytes = df_src.to_json(orient="records").encode("utf-8")
    df_json, _ = load_file_bytes(json_bytes, "data.json")
    assert len(df_json) == 2

    pq_buf = BytesIO()
    df_src.to_parquet(pq_buf, index=False)
    df_pq, _ = load_file_bytes(pq_buf.getvalue(), "data.parquet")
    assert len(df_pq) == 2

    # Stacking & ZIP
    stacked = stack_tables({"f1.csv": df_src, "f2.csv": df_src}, add_source_col=True, drop_exact_duplicates=True)
    assert len(stacked) == 2
    assert "source_file" in stacked.columns

    zbytes = to_zip_bytes({"a.txt": b"hello"})
    with zipfile.ZipFile(BytesIO(zbytes)) as zf:
        assert zf.namelist() == ["a.txt"]


def test_merge_multiple_tables_and_overrides():
    df1 = pd.DataFrame({"protein_accession": ["P00001", "P00002", "P00003"], "score": [95.3, 88.1, 45.2]})
    df2 = pd.DataFrame({"accession": ["P00001", "P00002"], "score": [99.9, 88.1], "cohort": ["A", "B"]})
    fasta_bytes = (REPO_DIR / "Sample.fasta").read_bytes()
    df3, _ = load_file_bytes(fasta_bytes, "Sample.fasta")

    res = merge_multiple_tables(
        [("run1.csv", df1), ("run2.csv", df2), ("Sample.fasta", df3)],
        mode="enrich",
    )
    assert res.total_base_rows == 3
    assert res.final_rows == 3
    assert len(res.steps) == 2
    assert "cohort" in res.df.columns
    assert "gene_name" in res.df.columns
    # Duplicate column 'score' removed by default
    assert "score_added" not in res.df.columns
    assert "score" in res.all_dropped_duplicate_cols

    # Verify explicit key_overrides are respected
    res_ov = merge_multiple_tables(
        [("run1.csv", df1), ("run2.csv", df2)],
        key_overrides={"run2.csv": ("protein_accession", "accession")},
    )
    assert res_ov.steps[0].left_key == "protein_accession"
    assert res_ov.steps[0].right_key == "accession"


def test_classify_shared_columns_and_per_file_merge():
    # Proteome Discoverer-style exports with a blank spacer row each
    def _to_csv_loaded(df: pd.DataFrame, name: str) -> pd.DataFrame:
        raw = df.to_csv(index=False).encode("utf-8")
        loaded, _meta = load_file_bytes(raw, name)
        return loaded

    f1 = _to_csv_loaded(
        pd.DataFrame(
            {
                "Protein FDR Confidence Combined": ["High", "High", "High", None],
                "Master": ["Master Protein", "Master Protein", "Master Protein", None],
                "Accession": ["P1", "P2", "P3", None],
                "Description": ["Prot 1", "Prot 2", "Prot 3", None],
                "MW in kDa": [40.1, 50.2, 60.3, None],
                "% Coverage": [50, 40, 30, None],
                "# Peptides": [10, 8, 6, None],
                "# PSMs": [25, 20, 15, None],
                "# Unique Peptides": [9, 7, 5, None],
            }
        ),
        "sample1.csv",
    )
    f2 = _to_csv_loaded(
        pd.DataFrame(
            {
                "Protein FDR Confidence Combined": ["High", "High", "High", None],
                "Master": ["Master Protein", "Master Protein", "Master Protein", None],
                "Accession": ["P1", "P2", "P4", None],
                "Description": ["Prot 1", "Prot 2", "Prot 4", None],
                "MW in kDa": [40.1, 50.2, 70.4, None],
                "% Coverage": [72, 18, 55, None],
                "# Peptides": [15, 3, 12, None],
                "# PSMs": [44, 5, 30, None],
                "# Unique Peptides": [14, 2, 10, None],
            }
        ),
        "sample2.csv",
    )
    f3 = _to_csv_loaded(
        pd.DataFrame(
            {
                "Protein FDR Confidence Combined": ["High", "High", "High", None],
                "Master": ["Master Protein", "Master Protein", "Master Protein", None],
                "Accession": ["P1", "P3", "P5", None],
                "Description": ["Prot 1", "Prot 3", "Prot 5", None],
                "MW in kDa": [40.1, 60.3, 80.5, None],
                "% Coverage": [61, 45, 22, None],
                "# Peptides": [13, 9, 4, None],
                "# PSMs": [33, 21, 7, None],
                "# Unique Peptides": [11, 8, 3, None],
            }
        ),
        "sample3.csv",
    )

    # Blank spacer rows dropped on load
    assert len(f1) == 3
    assert len(f2) == 3
    assert len(f3) == 3

    # Low-cardinality constant columns must not beat Accession as join key
    assert suggest_key_pair(f1, f2)[:2] == ("Accession", "Accession")

    tables = [("sample1.csv", f1), ("sample2.csv", f2), ("sample3.csv", f3)]
    same_cols, diff_cols, _pct = classify_shared_columns(tables)
    assert "Protein FDR Confidence Combined" in same_cols
    assert "Master" in same_cols
    assert "Description" in same_cols
    assert "MW in kDa" in same_cols
    for metric in ("% Coverage", "# Peptides", "# PSMs", "# Unique Peptides"):
        assert metric in diff_cols

    res = merge_multiple_tables(
        tables,
        mode="combine_all",
        per_file_cols=diff_cols,
        group_per_file_cols=True,
    )
    assert set(res.df["Accession"]) == {"P1", "P2", "P3", "P4", "P5"}
    # Shared metadata filled across all files, including P4 (only in f2) and P5 (only in f3)
    assert res.df["Description"].isna().sum() == 0
    assert res.df["MW in kDa"].isna().sum() == 0
    assert res.df.loc[res.df["Accession"] == "P4", "Description"].iloc[0] == "Prot 4"
    assert res.df.loc[res.df["Accession"] == "P5", "MW in kDa"].iloc[0] == 80.5

    # Per-file metric columns are labeled and grouped by metric
    expected_tail = [
        "% Coverage (sample1)",
        "% Coverage (sample2)",
        "% Coverage (sample3)",
        "# Peptides (sample1)",
        "# Peptides (sample2)",
        "# Peptides (sample3)",
        "# PSMs (sample1)",
        "# PSMs (sample2)",
        "# PSMs (sample3)",
        "# Unique Peptides (sample1)",
        "# Unique Peptides (sample2)",
        "# Unique Peptides (sample3)",
    ]
    assert list(res.df.columns) == [
        "Protein FDR Confidence Combined",
        "Master",
        "Accession",
        "Description",
        "MW in kDa",
    ] + expected_tail


def test_unique_file_labels_shortening():
    names = [
        "automatic_20261222_1_runA_20261222_PD0.xlsx",
        "automatic_20261222_2_runB_20261222_PD0.xlsx",
        "automatic_20261222_3_runC_20261222_PD0.xlsx",
    ]
    assert unique_file_labels(names, shorten=False) == [
        "automatic_20261222_1_runA_20261222_PD0",
        "automatic_20261222_2_runB_20261222_PD0",
        "automatic_20261222_3_runC_20261222_PD0",
    ]
    assert unique_file_labels(names, shorten=True) == [
        "1_runA",
        "2_runB",
        "3_runC",
    ]

    # Safety fallback when stripping would leave empty/colliding names
    identical = ["prefix_same_suffix.xlsx", "prefix_same_suffix.xlsx"]
    assert unique_file_labels(identical, shorten=True) == [
        "prefix_same_suffix",
        "prefix_same_suffix_2",
    ]

    # Short prefix (< 6 chars) is kept intact
    short_names = ["run_a.xlsx", "run_b.xlsx"]
    assert unique_file_labels(short_names, shorten=True) == ["run_a", "run_b"]


def test_reorder_merged_columns_metric_and_file_grouping():
    df = pd.DataFrame(
        {
            "Accession": ["P1"],
            "Description": ["Prot 1"],
            "MW in kDa": [40.0],
            "# Peptides (r1)": [10],
            "% Coverage (r1)": [50],
            "# Peptides (r2)": [12],
            "% Coverage (r2)": [55],
        }
    )
    by_metric = reorder_merged_columns(
        df,
        shared_col_order=["MW in kDa", "Description"],
        per_file_col_order=["% Coverage", "# Peptides"],
        file_labels=["r1", "r2"],
        group_by="metric",
    )
    assert list(by_metric.columns) == [
        "Accession",
        "MW in kDa",
        "Description",
        "% Coverage (r1)",
        "% Coverage (r2)",
        "# Peptides (r1)",
        "# Peptides (r2)",
    ]

    by_file = reorder_merged_columns(
        df,
        shared_col_order=["Description", "MW in kDa"],
        per_file_col_order=["# Peptides", "% Coverage"],
        file_labels=["r2", "r1"],
        group_by="file",
    )
    assert list(by_file.columns) == [
        "Accession",
        "Description",
        "MW in kDa",
        "# Peptides (r2)",
        "% Coverage (r2)",
        "# Peptides (r1)",
        "% Coverage (r1)",
    ]


def test_fast_xlsx_io_round_trip_and_header_row():
    df = pd.DataFrame(
        {
            "Accession": ["P1", "P2", "P3"],
            "MW": [41.8, None, 628.7],
            "Label": ["Actin", "MissingMW", None],
            "Count": [10, 20, 30],
        }
    )
    raw = to_excel_bytes(df)
    loaded, meta = load_file_bytes(raw, "roundtrip.xlsx")
    assert meta["format"] == "xlsx"
    assert loaded.shape == df.shape
    assert list(loaded.columns) == list(df.columns)
    assert loaded.loc[0, "Accession"] == "P1"
    assert pd.isna(loaded.loc[1, "MW"])
    assert pd.isna(loaded.loc[2, "Label"])
    assert float(loaded.loc[0, "MW"]) == pytest.approx(41.8)
    assert int(loaded.loc[2, "Count"]) == 30

    # Header row > 0 and multi-sheet
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="First", startrow=2, index=False)
        df.iloc[:1].to_excel(writer, sheet_name="Second", index=False)
    loaded_h, _ = load_file_bytes(buf.getvalue(), "offset.xlsx", sheet_name="First", header_row=2)
    assert loaded_h.shape == df.shape
    assert list(loaded_h.columns) == list(df.columns)
    loaded_s2, _ = load_file_bytes(buf.getvalue(), "offset.xlsx", sheet_name="Second")
    assert len(loaded_s2) == 1


def test_classify_shared_columns_mixed_numeric_and_string():
    t1 = pd.DataFrame(
        {
            "ID": ["A", "B", "C"],
            "MW": [10.0, 20.0, 30.0],
            "Note": ["same", "same", "same"],
            "Score": [1.5, 2.5, 3.5],
        }
    )
    t2 = pd.DataFrame(
        {
            "ID": ["A", "B", "C"],
            "MW": [10.0, 20.0, 30.0],
            "Note": ["same", "same", "same"],
            "Score": [9.1, 0.2, 8.8],
        }
    )
    same_cols, diff_cols, pct = classify_shared_columns([("t1.xlsx", t1), ("t2.xlsx", t2)])
    assert same_cols == ["MW", "Note"]
    assert diff_cols == ["Score"]
    assert pct["MW"] == 100.0
    assert pct["Note"] == 100.0
    assert pct["Score"] == 0.0
