#!/usr/bin/env python3
"""Convert AllTheBacteria metadata SQLite tables to Parquet format."""

import argparse
import math
import re
import sqlite3
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

COMPRESSION_CHOICES = ["zstd", "snappy", "gzip", "lz4", "brotli", "none"]

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

# Exact base-10 integer without leading zeros (except "0"), "+", or whitespace.
_INT_RE = re.compile(r"\A(?:0|-?[1-9][0-9]*)\Z")

# Exact decimal or scientific-notation float without leading zeros on the
# integer part, "+", whitespace, trailing newlines, or non-finite words.
_FLOAT_RE = re.compile(
    r"\A-?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]+[eE][+-]?[0-9]+|\.[0-9]+|[eE][+-]?[0-9]+)"
    r"|\.[0-9]+(?:[eE][+-]?[0-9]+)?)\Z"
)

# Monotonic widening order: int64 -> float64 -> large_string -> large_binary.
_TYPE_RANK = {
    pa.int64(): 0,
    pa.float64(): 1,
    pa.large_string(): 2,
    pa.large_binary(): 3,
}


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert SQLite tables to Parquet files.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "sqlite_path",
        type=Path,
        help="path to the input SQLite database",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("metadata/parquet"),
        help="directory for output Parquet files",
    )
    parser.add_argument(
        "-t",
        "--tables",
        nargs="+",
        metavar="TABLE",
        help="convert only these tables (default: all)",
    )
    parser.add_argument(
        "-c",
        "--chunk-size",
        type=_positive_int,
        default=100_000,
        help="rows per read/write chunk",
    )
    parser.add_argument(
        "-s",
        "--sample-size",
        type=_positive_int,
        default=10_000,
        help="rows sampled for schema type detection",
    )
    parser.add_argument(
        "--compression",
        choices=COMPRESSION_CHOICES,
        default="zstd",
        help="Parquet compression codec",
    )
    return parser.parse_args(argv)


def quote_identifier(name: str) -> str:
    """Escape a SQLite identifier with double quotes."""
    return '"' + name.replace('"', '""') + '"'


def open_sqlite_readonly(sqlite_path: Path) -> sqlite3.Connection:
    """Open a SQLite database in read-only mode with proper URI encoding."""
    uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def get_tables(conn: sqlite3.Connection) -> list[str]:
    """Return user table names, excluding SQLite internal tables."""
    cursor = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    )
    return [row[0] for row in cursor.fetchall()]


def get_row_count(conn: sqlite3.Connection, table: str) -> int:
    quoted = quote_identifier(table)
    cursor = conn.execute(f"SELECT COUNT(*) FROM {quoted}")
    return cursor.fetchone()[0]


def _classify_value(val: object) -> pa.DataType | None:
    """Classify a single SQLite cell value into its narrowest lossless Arrow type."""
    if val is None:
        return None
    val_type = type(val)
    if val_type is int:
        if _INT64_MIN <= val <= _INT64_MAX:
            return pa.int64()
        return pa.large_string()
    if val_type is float:
        return pa.float64()
    if val_type is bytes:
        return pa.large_binary()
    if val_type is str:
        if _INT_RE.match(val):
            iv = int(val)
            if _INT64_MIN <= iv <= _INT64_MAX:
                return pa.int64()
            return pa.large_string()
        if _FLOAT_RE.match(val):
            fv = float(val)
            if math.isfinite(fv):
                return pa.float64()
            return pa.large_string()
        return pa.large_string()
    return pa.large_string()


def _widen_type(current: pa.DataType | None, observed: pa.DataType | None) -> pa.DataType | None:
    if observed is None:
        return current
    if current is None:
        return observed
    return observed if _TYPE_RANK[observed] > _TYPE_RANK[current] else current


def _infer_column_type(
    values: Sequence[object], base_type: pa.DataType | None = None
) -> pa.DataType:
    inferred = base_type
    for val in values:
        inferred = _widen_type(inferred, _classify_value(val))
        if inferred == pa.large_binary():
            return inferred
    return inferred if inferred is not None else pa.large_string()


def _convert_column(
    values: Sequence[object], target_type: pa.DataType
) -> tuple[pa.Array | None, pa.DataType | None]:
    """Convert a chunk column strictly to target_type, or return a widened type."""
    if target_type == pa.int64():
        out_int: list[int | None] = []
        append_int = out_int.append
        for val in values:
            if val is None:
                append_int(None)
            elif type(val) is int and _INT64_MIN <= val <= _INT64_MAX:
                append_int(val)
            elif type(val) is str and _INT_RE.match(val):
                iv = int(val)
                if _INT64_MIN <= iv <= _INT64_MAX:
                    append_int(iv)
                else:
                    return None, _infer_column_type(values, pa.large_string())
            else:
                return None, _infer_column_type(values, target_type)
        return pa.array(out_int, type=pa.int64()), None

    if target_type == pa.float64():
        out_flt: list[float | None] = []
        append_flt = out_flt.append
        for val in values:
            if val is None:
                append_flt(None)
            elif type(val) is float:
                append_flt(val)
            elif type(val) is int and _INT64_MIN <= val <= _INT64_MAX:
                append_flt(float(val))
            elif type(val) is str:
                if _INT_RE.match(val):
                    iv = int(val)
                    if _INT64_MIN <= iv <= _INT64_MAX:
                        append_flt(float(iv))
                    else:
                        return None, _infer_column_type(values, pa.large_string())
                elif _FLOAT_RE.match(val):
                    fv = float(val)
                    if math.isfinite(fv):
                        append_flt(fv)
                    else:
                        return None, _infer_column_type(values, pa.large_string())
                else:
                    return None, _infer_column_type(values, target_type)
            else:
                return None, _infer_column_type(values, target_type)
        return pa.array(out_flt, type=pa.float64()), None

    if target_type == pa.large_string():
        out_str: list[str | None] = []
        append_str = out_str.append
        for val in values:
            if val is None:
                append_str(None)
            elif type(val) is str:
                append_str(val)
            elif type(val) is bytes:
                return None, pa.large_binary()
            else:
                append_str(str(val))
        return pa.array(out_str, type=pa.large_string()), None

    if target_type == pa.large_binary():
        out_bin: list[bytes | None] = []
        append_bin = out_bin.append
        for val in values:
            if val is None:
                append_bin(None)
            elif type(val) is bytes:
                append_bin(val)
            elif type(val) is str:
                append_bin(val.encode("utf-8"))
            else:
                append_bin(str(val).encode("utf-8"))
        return pa.array(out_bin, type=pa.large_binary()), None

    raise ValueError(f"Unsupported Arrow target type: {target_type}")


def build_schema(
    conn: sqlite3.Connection, table: str, sample_size: int = 10_000
) -> pa.Schema:
    """Build Arrow schema by sampling data and detecting exact column types.

    SQLite allows mixed types in a column (e.g. sra_bytes can be int OR
    semicolon-separated string). We read native SQLite values from a sample
    without float upcasting, keeping leading-zero strings as strings and
    promoting to int64/float64 only when every non-null sampled value fits
    strictly.
    """
    if sample_size <= 0:
        raise ValueError("sample_size must be a positive integer")
    quoted = quote_identifier(table)
    cursor = conn.execute(
        f"SELECT * FROM {quoted} ORDER BY RANDOM() LIMIT ?", (sample_size,)
    )
    columns = [desc[0] for desc in cursor.description]
    rows = cursor.fetchall()
    if not rows:
        return pa.schema([pa.field(col, pa.large_string()) for col in columns])

    fields = [
        pa.field(col, _infer_column_type(col_values))
        for col, col_values in zip(columns, zip(*rows))
    ]
    return pa.schema(fields)


def _validate_output_table_name(table: str) -> None:
    if not table or "/" in table or "\\" in table or "\x00" in table or table in (".", ".."):
        raise ValueError(f"Unsafe table name for Parquet output filename: {table!r}")


def convert_table(
    conn: sqlite3.Connection,
    table: str,
    out_dir: Path,
    chunk_size: int = 100_000,
    sample_size: int = 10_000,
    compression: str = "zstd",
) -> dict:
    """Convert a single SQLite table to Parquet, writing in chunks.

    If a later chunk contains values incompatible with the sampled schema
    (for example, rare mixed strings outside the initial sample), the affected
    column types are widened automatically and the table is re-exported cleanly
    so no values are coerced to NULL.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    _validate_output_table_name(table)

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{table}.parquet"
    tmp_path = out_dir / f".{table}.parquet.tmp"
    row_count = get_row_count(conn, table)
    schema = build_schema(conn, table, sample_size)
    quoted = quote_identifier(table)
    pq_compression = None if compression == "none" else compression

    t0 = time.time()
    while True:
        num_cols = sum(
            1
            for f in schema
            if pa.types.is_integer(f.type) or pa.types.is_floating(f.type)
        )
        print(
            f"  {table}: {row_count:,} rows, {len(schema)} cols ({num_cols} numeric)",
            flush=True,
        )

        writer = pq.ParquetWriter(tmp_path, schema, compression=pq_compression)
        rows_written = 0
        widened_fields: dict[str, pa.DataType] = {}
        completed = False

        try:
            cursor = conn.execute(f"SELECT * FROM {quoted}")
            while True:
                rows = cursor.fetchmany(chunk_size)
                if not rows:
                    break
                col_tuples = list(zip(*rows))
                arrays: dict[str, pa.Array] = {}
                for field, col_values in zip(schema, col_tuples):
                    arr, widened_type = _convert_column(col_values, field.type)
                    if widened_type is not None:
                        widened_fields[field.name] = widened_type
                    elif arr is not None:
                        arrays[field.name] = arr
                if widened_fields:
                    break
                arrow_table = pa.table(arrays, schema=schema)
                writer.write_table(arrow_table)
                rows_written += len(rows)
                print(
                    f"    {rows_written:,}/{row_count:,} rows written",
                    end="\r",
                    flush=True,
                )
            if not widened_fields:
                print()
                completed = True
        finally:
            writer.close()
            if not completed:
                tmp_path.unlink(missing_ok=True)

        if widened_fields:
            changes = ", ".join(
                f"{name}: {schema.field(name).type} -> {new_type}"
                for name, new_type in widened_fields.items()
            )
            print(
                f"\n    Widening schema for {table} ({changes}); restarting table...",
                flush=True,
            )
            schema = pa.schema(
                [
                    pa.field(f.name, widened_fields.get(f.name, f.type))
                    for f in schema
                ]
            )
            continue

        tmp_path.replace(out_path)
        break

    elapsed = time.time() - t0
    file_size = out_path.stat().st_size
    return {
        "table": table,
        "rows": rows_written,
        "expected": row_count,
        "size_mb": file_size / (1024 * 1024),
        "seconds": elapsed,
    }


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)

    if not args.sqlite_path.exists():
        print(f"Error: {args.sqlite_path} not found")
        sys.exit(1)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    conn = open_sqlite_readonly(args.sqlite_path)

    try:
        all_tables = get_tables(conn)
        if args.tables:
            missing = set(args.tables) - set(all_tables)
            if missing:
                print(
                    f"Error: tables not found in database: {', '.join(sorted(missing))}"
                )
                sys.exit(1)
            tables = list(dict.fromkeys(args.tables))
        else:
            tables = all_tables

        print(f"Found {len(tables)} tables: {', '.join(tables)}\n")

        results = []
        for table in tables:
            result = convert_table(
                conn,
                table,
                args.output_dir,
                chunk_size=args.chunk_size,
                sample_size=args.sample_size,
                compression=args.compression,
            )
            results.append(result)
    finally:
        conn.close()

    print("\n--- Summary ---")
    total_size = 0.0
    all_match = True
    for r in results:
        match = "OK" if r["rows"] == r["expected"] else "MISMATCH"
        if match != "OK":
            all_match = False
        total_size += r["size_mb"]
        print(
            f"  {r['table']:25s} {r['rows']:>10,} rows  "
            f"{r['size_mb']:8.1f} MB  {r['seconds']:6.1f}s  [{match}]"
        )
    print(f"\n  Total Parquet size: {total_size:.1f} MB")

    sqlite_size = args.sqlite_path.stat().st_size / (1024 * 1024)
    print(f"  SQLite size:       {sqlite_size:.1f} MB")
    if total_size > 0:
        print(f"  Compression ratio: {sqlite_size / total_size:.1f}x")
    else:
        print("  Compression ratio: N/A")

    if not all_match:
        print("\nWARNING: Row count mismatch detected!")
        sys.exit(1)

    print("\nAll tables converted successfully.")


if __name__ == "__main__":
    main()
