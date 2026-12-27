# Universal File Merger

A beginner-friendly Streamlit web app for merging, annotating, and stacking data across **Excel (`.xlsx`, `.xls`)**, **CSV**, **TSV**, **TXT**, **FASTA (`.fasta`, `.fa`, `.faa`)**, **JSON**, **Parquet**, and **gzipped (`.gz`)** files.

## Workflows
1. **Add matching columns to file (default):** Drop 2 or more files into one unified uploader and merge them all into a single combined file — no separate main/annotation setup required.
2. **Annotate File(s):** Optional mode for annotating 1 or more target files against a reference/FASTA file with separate per-file outputs and batch ZIP downloads.
3. **Stack files together (combine rows):** Combine rows vertically across multiple files with an optional `source_file` column.

## Key Features
- **Zero-config start:** Upload your files and see the merged result immediately — no sidebar setup or mandatory preview clicks.
- **Plain-English merge modes:** Choose from intuitive options like *"Keep all rows from my main file and add matching details"* instead of SQL join jargon.
- **Automatic duplicate column removal & per-file metric detection:** Identical shared columns (e.g., `Description`, `MW in kDa`) are merged once with blank cells filled automatically, while shared columns whose values differ per file (e.g., `% Coverage`, `# Peptides`, `# PSMs`, `# Unique Peptides`) are automatically kept as labeled per-file columns grouped by metric.
- **Smart key auto-matching:** Automatically suggests the best matching columns across files and normalizes case, whitespace, and `.0` number formatting.
- **UniProt-aware FASTA parsing:** Extracts `accession`, `entry_name`, `protein_name`, `gene_name`, `organism`, `description`, `sequence`, and `seq_length`.
- **Fast large-file handling:** Fast XML `.xlsx` sheet listing, session-state file/merge caching, 2,000-row fast preview for files >25k rows, and on-demand **Prepare download** serialization.

## Try It Locally
```bash
pip install -r requirements.txt
streamlit run merge_app.py
```

Click **Try with sample files** in the app header to test with the included `Sample_data.csv` and `Sample.fasta`.

## Deploying on Streamlit Cloud
1. Create a new app at https://share.streamlit.io
2. Select this repository
3. Set main file to `merge_app.py`
