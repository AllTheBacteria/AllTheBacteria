# SQLite to Parquet converter

Converts AllTheBacteria metadata SQLite tables to Parquet format for faster
analytical queries and reduced storage.

## Requirements

- Python 3.10+
- pyarrow

## Usage

```
python sqlite_to_parquet.py <sqlite_path> [options]
```

### Arguments

| Argument | Default | Description |
|----------|---------|-------------|
| `sqlite_path` | (required) | Path to the input SQLite database |
| `-o`, `--output-dir` | `metadata/parquet` | Directory for output Parquet files |
| `-t`, `--tables` | all | Convert only specific tables |
| `-c`, `--chunk-size` | `100000` | Rows per read/write chunk |
| `-s`, `--sample-size` | `10000` | Rows sampled for schema type detection |
| `--compression` | `zstd` | Parquet compression: zstd, snappy, gzip, lz4, brotli, none |

### Examples

Convert all tables with default settings:

```bash
python sqlite_to_parquet.py metadata/atb.metadata.202505.sqlite
```

Convert specific tables with snappy compression:

```bash
python sqlite_to_parquet.py metadata/atb.metadata.202505.sqlite \
    -t biosample sra \
    --compression snappy
```

## How it works

1. Samples rows directly from SQLite to detect column types (`int64`, `float64`,
   `large_string`, or `large_binary`) without float upcasting or stripping
   leading zeros from string identifiers.
2. Reads and writes data in chunks to keep memory usage bounded. If a later
   chunk contains values incompatible with the sampled numeric type (e.g., rare
   semicolon-separated strings outside the sample), the column type is widened
   automatically and the table is re-exported cleanly with no silent `NULL`
   coercion.
3. Writes Parquet files with the chosen compression codec (zstd by default).
4. Verifies row counts match between source and output.

## Testing

```bash
pytest reproducibility/sqlite_to_parquet/test_sqlite_to_parquet.py
```
