"""Tests for sqlite_to_parquet.py."""

import math
import sqlite3
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import sqlite_to_parquet as s2p


def _make_db(
    path: Path, statements: list[str], inserts: list[tuple[str, list[tuple]]] = ()
) -> Path:
    conn = sqlite3.connect(path)
    try:
        for stmt in statements:
            conn.execute(stmt)
        for sql, rows in inserts:
            conn.executemany(sql, rows)
        conn.commit()
    finally:
        conn.close()
    return path


def test_get_tables_excludes_sqlite_internal_tables(tmp_path: Path):
    db = _make_db(
        tmp_path / "internal.sqlite",
        [
            "CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)",
            "CREATE TABLE sqliteXuser (x INT)",
            "CREATE TABLE my_sqlite_table (x INT)",
        ],
        [("INSERT INTO samples (name) VALUES (?)", [("A",)])],
    )
    conn = s2p.open_sqlite_readonly(db)
    try:
        # Confirm sqlite_sequence actually exists in sqlite_master.
        raw = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        assert "sqlite_sequence" in raw

        tables = s2p.get_tables(conn)
        assert "sqlite_sequence" not in tables
        assert set(tables) == {"samples", "sqliteXuser", "my_sqlite_table"}
    finally:
        conn.close()


def test_open_sqlite_readonly_special_uri_characters(tmp_path: Path):
    db = _make_db(
        tmp_path / "atb#meta?v=1%20test.sqlite",
        ["CREATE TABLE meta (x INT)"],
        [("INSERT INTO meta VALUES (?)", [(42,)])],
    )
    conn = s2p.open_sqlite_readonly(db)
    try:
        assert s2p.get_tables(conn) == ["meta"]
        assert s2p.get_row_count(conn, "meta") == 1
        # Verify the URI truly opened read-only and did not truncate at '#'.
        assert not (tmp_path / "atb").exists()
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO meta VALUES (99)")
    finally:
        conn.close()


def test_identifier_escaping_with_double_quotes(tmp_path: Path):
    table_name = 'weird "quoted" table'
    quoted = s2p.quote_identifier(table_name)
    db = _make_db(
        tmp_path / "quoted.sqlite",
        [f"CREATE TABLE {quoted} (val INT)"],
        [(f"INSERT INTO {quoted} VALUES (?)", [(1,), (2,)])],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        assert s2p.get_tables(conn) == [table_name]
        assert s2p.get_row_count(conn, table_name) == 2
        res = s2p.convert_table(conn, table_name, out_dir)
    finally:
        conn.close()

    assert res["rows"] == 2
    tbl = pq.read_table(out_dir / f"{table_name}.parquet")
    assert tbl["val"].to_pylist() == [1, 2]


def test_int64_precision_beyond_2_to_53_and_nullable_ints(tmp_path: Path):
    big_values = [
        0,
        1,
        -7,
        (1 << 53) + 1,  # 9007199254740993: loses precision if routed through float64
        (1 << 63) - 1,  # INT64_MAX
        -(1 << 63),     # INT64_MIN
        None,
    ]
    text_int_values = [
        "0",
        "1",
        "-7",
        str((1 << 53) + 1),
        str((1 << 63) - 1),
        str(-(1 << 63)),
        None,
    ]
    overflow_int_strings = [
        "42",
        str(1 << 63),  # overflows signed int64 -> must stay large_string, not crash/truncate
        "99999999999999999999999",
        None,
        "0",
        "-1",
        "7",
    ]
    db = _make_db(
        tmp_path / "ints.sqlite",
        ["CREATE TABLE t (native_int INT, text_int TEXT, huge_int TEXT)"],
        [
            (
                "INSERT INTO t VALUES (?, ?, ?)",
                list(zip(big_values, text_int_values, overflow_int_strings)),
            )
        ],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "t", out_dir, chunk_size=3)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "t.parquet")
    assert tbl.schema.field("native_int").type == pa.int64()
    assert tbl.schema.field("text_int").type == pa.int64()
    assert tbl.schema.field("huge_int").type == pa.large_string()
    assert tbl["native_int"].to_pylist() == big_values
    assert tbl["text_int"].to_pylist() == big_values
    assert tbl["huge_int"].to_pylist() == overflow_int_strings


def test_scientific_notation_leading_zeros_and_special_strings(tmp_path: Path):
    rows = [
        ("1e-3", "00123", "+42", " 10 ", "42\n", "1.5\n", "inf", "nan", "1e500", "-0", 1.5),
        ("1e5", "00456", "-5", "20", "7", "2.5", "1.0", "2.0", "2.5", "0", None),
        ("-2E-4", "0", "0", "30", None, None, None, None, None, "1", -0.25),
        ("0", "00001", "7", "40", "9", "3.0", "3.0", "4.0", "3.0", "2", 0.0),
    ]
    db = _make_db(
        tmp_path / "strings.sqlite",
        [
            (
                "CREATE TABLE t ("
                "sci TEXT, lz TEXT, plus_sign TEXT, padded TEXT, "
                "nl_int TEXT, nl_flt TEXT, "
                "inf_str TEXT, nan_str TEXT, ovf_flt TEXT, neg_zero TEXT, native_flt REAL)"
            )
        ],
        [("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "t", out_dir)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "t.parquet")
    assert tbl.schema.field("sci").type == pa.float64()
    assert tbl["sci"].to_pylist() == pytest.approx([1e-3, 1e5, -2e-4, 0.0])

    assert tbl.schema.field("native_flt").type == pa.float64()
    assert tbl["native_flt"].to_pylist() == [1.5, None, -0.25, 0.0]

    # Leading-zero IDs, explicit "+", whitespace, trailing newlines, literal
    # "inf"/"nan", float overflow, and "-0" must all stay lossless strings.
    str_cols = (
        "lz", "plus_sign", "padded", "nl_int", "nl_flt",
        "inf_str", "nan_str", "ovf_flt", "neg_zero",
    )
    for col in str_cols:
        assert tbl.schema.field(col).type == pa.large_string(), col
    assert tbl["lz"].to_pylist() == ["00123", "00456", "0", "00001"]
    assert tbl["plus_sign"].to_pylist() == ["+42", "-5", "0", "7"]
    assert tbl["padded"].to_pylist() == [" 10 ", "20", "30", "40"]
    assert tbl["nl_int"].to_pylist() == ["42\n", "7", None, "9"]
    assert tbl["nl_flt"].to_pylist() == ["1.5\n", "2.5", None, "3.0"]
    assert tbl["inf_str"].to_pylist() == ["inf", "1.0", None, "3.0"]
    assert tbl["nan_str"].to_pylist() == ["nan", "2.0", None, "4.0"]
    assert tbl["ovf_flt"].to_pylist() == ["1e500", "2.5", None, "3.0"]
    assert tbl["neg_zero"].to_pylist() == ["-0", "0", "1", "2"]


def test_mixed_values_outside_sample_widen_without_null_coercion(tmp_path: Path, monkeypatch):
    # Force build_schema to observe only the pure-int initial schema (simulating
    # rare mixed values missed by the random 10k sample on a 2.4M-row table).
    rows = [(i, str(1000 + i), str(i)) for i in range(20)]
    # Chunk 2 introduces a float in col 'int_to_flt' and semicolon string in 'sra_bytes'.
    rows.append((20, "12345;67890", "3.5"))
    # Chunk 3 introduces a leading-zero string in 'int_to_flt' -> widens float64 -> large_string.
    rows.append((21, "99999", "0007"))

    db = _make_db(
        tmp_path / "mixed.sqlite",
        ["CREATE TABLE sra (id INT, sra_bytes TEXT, int_to_flt TEXT)"],
        [("INSERT INTO sra VALUES (?, ?, ?)", rows)],
    )
    out_dir = tmp_path / "out"

    monkeypatch.setattr(
        s2p,
        "build_schema",
        lambda conn, table, sample_size=10_000: pa.schema(
            [
                pa.field("id", pa.int64()),
                pa.field("sra_bytes", pa.int64()),
                pa.field("int_to_flt", pa.int64()),
            ]
        ),
    )

    conn = s2p.open_sqlite_readonly(db)
    try:
        res = s2p.convert_table(conn, "sra", out_dir, chunk_size=10, sample_size=5)
    finally:
        conn.close()

    assert res["rows"] == len(rows)
    assert res["expected"] == len(rows)
    assert not (out_dir / ".sra.parquet.tmp").exists()

    tbl = pq.read_table(out_dir / "sra.parquet")
    assert tbl.schema.field("id").type == pa.int64()
    assert tbl.schema.field("sra_bytes").type == pa.large_string()
    assert tbl.schema.field("int_to_flt").type == pa.large_string()
    assert tbl["sra_bytes"].null_count == 0
    assert tbl["int_to_flt"].null_count == 0
    assert tbl["sra_bytes"].to_pylist()[20] == "12345;67890"
    assert tbl["int_to_flt"].to_pylist()[20:] == ["3.5", "0007"]


def test_int_widens_to_float_outside_sample(tmp_path: Path, monkeypatch):
    rows = [(i, str(i)) for i in range(12)] + [(12, "1e-3"), (13, "2.5")]
    db = _make_db(
        tmp_path / "int_to_float.sqlite",
        ["CREATE TABLE metrics (id INT, val TEXT)"],
        [("INSERT INTO metrics VALUES (?, ?)", rows)],
    )
    out_dir = tmp_path / "out"
    monkeypatch.setattr(
        s2p,
        "build_schema",
        lambda conn, table, sample_size=10_000: pa.schema(
            [pa.field("id", pa.int64()), pa.field("val", pa.int64())]
        ),
    )

    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "metrics", out_dir, chunk_size=5)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "metrics.parquet")
    assert tbl.schema.field("val").type == pa.float64()
    assert tbl["val"].null_count == 0
    assert tbl["val"].to_pylist()[-2:] == pytest.approx([1e-3, 2.5])


def test_blob_and_mixed_blob_columns(tmp_path: Path):
    rows = [
        (b"\x00\xff\xfe", b"\xff\x01"),
        (None, "plain_text"),
        (b"abc", 42),
    ]
    db = _make_db(
        tmp_path / "blobs.sqlite",
        ["CREATE TABLE b (pure_blob BLOB, mixed_blob BLOB)"],
        [("INSERT INTO b VALUES (?, ?)", rows)],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "b", out_dir, chunk_size=2)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "b.parquet")
    assert tbl.schema.field("pure_blob").type == pa.large_binary()
    assert tbl.schema.field("mixed_blob").type == pa.large_binary()
    assert tbl["pure_blob"].to_pylist() == [b"\x00\xff\xfe", None, b"abc"]
    assert tbl["mixed_blob"].to_pylist() == [b"\xff\x01", b"plain_text", b"42"]


def test_empty_table_and_all_null_column(tmp_path: Path):
    db = _make_db(
        tmp_path / "empty_tbl.sqlite",
        [
            "CREATE TABLE empty_t (a INT, b TEXT)",
            "CREATE TABLE nulls_t (a INT, b TEXT)",
        ],
        [("INSERT INTO nulls_t VALUES (?, ?)", [(None, None), (None, None)])],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        res_empty = s2p.convert_table(conn, "empty_t", out_dir)
        res_nulls = s2p.convert_table(conn, "nulls_t", out_dir)
    finally:
        conn.close()

    assert res_empty["rows"] == 0 and res_empty["expected"] == 0
    tbl_empty = pq.read_table(out_dir / "empty_t.parquet")
    assert tbl_empty.num_rows == 0
    assert tbl_empty.column_names == ["a", "b"]

    assert res_nulls["rows"] == 2 and res_nulls["expected"] == 2
    tbl_nulls = pq.read_table(out_dir / "nulls_t.parquet")
    assert tbl_nulls["a"].to_pylist() == [None, None]
    assert tbl_nulls["b"].to_pylist() == [None, None]


def test_main_empty_database_no_zero_division(tmp_path: Path, capsys):
    db = _make_db(tmp_path / "empty_db.sqlite", [])
    out_dir = tmp_path / "out"
    s2p.main([str(db), "-o", str(out_dir)])
    captured = capsys.readouterr().out
    assert "Found 0 tables:" in captured
    assert "Compression ratio: N/A" in captured
    assert "All tables converted successfully." in captured


def test_main_cli_end_to_end_and_options(tmp_path: Path, capsys):
    db = _make_db(
        tmp_path / "atb#demo.sqlite",
        [
            (
                "CREATE TABLE biosample "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, accession TEXT, count INT)"
            ),
            "CREATE TABLE sra (run TEXT, sra_bytes TEXT)",
        ],
        [
            (
                "INSERT INTO biosample (accession, count) VALUES (?, ?)",
                [("SAMN001", 10), ("SAMN002", None)],
            ),
            (
                "INSERT INTO sra VALUES (?, ?)",
                [("SRR1", "100"), ("SRR2", "100;200")],
            ),
        ],
    )
    out_dir = tmp_path / "pq_out"
    s2p.main(
        [
            str(db),
            "-o",
            str(out_dir),
            "-t",
            "biosample",
            "biosample",
            "sra",
            "-c",
            "1",
            "-s",
            "10",
            "--compression",
            "none",
        ]
    )
    out = capsys.readouterr().out
    assert "All tables converted successfully." in out
    assert not (out_dir / "sqlite_sequence.parquet").exists()

    bio = pq.read_table(out_dir / "biosample.parquet")
    assert bio.schema.field("count").type == pa.int64()
    assert bio["count"].to_pylist() == [10, None]

    sra = pq.read_table(out_dir / "sra.parquet")
    assert sra.schema.field("sra_bytes").type == pa.large_string()
    assert sra["sra_bytes"].to_pylist() == ["100", "100;200"]


def test_cli_and_api_validation_errors(tmp_path: Path):
    db = _make_db(tmp_path / "val.sqlite", ["CREATE TABLE t (x INT)"])

    with pytest.raises(SystemExit) as exc:
        s2p.main([str(tmp_path / "nonexistent.sqlite"), "-o", str(tmp_path / "out")])
    assert exc.value.code == 1

    with pytest.raises(SystemExit) as exc:
        s2p.main([str(db), "-o", str(tmp_path / "out"), "-t", "missing_tbl"])
    assert exc.value.code == 1

    with pytest.raises(SystemExit) as exc:
        s2p.parse_args([str(db), "-c", "0"])
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        s2p.parse_args([str(db), "-s", "-5"])
    assert exc.value.code == 2

    conn = s2p.open_sqlite_readonly(db)
    try:
        with pytest.raises(ValueError, match="Unsafe table name"):
            s2p.convert_table(conn, "../escape", tmp_path / "out")
        with pytest.raises(ValueError, match="chunk_size"):
            s2p.convert_table(conn, "t", tmp_path / "out", chunk_size=0)
        with pytest.raises(ValueError, match="sample_size"):
            s2p.build_schema(conn, "t", sample_size=0)
    finally:
        conn.close()


def test_native_sqlite_inf_float_preserved(tmp_path: Path):
    db = _make_db(
        tmp_path / "inf.sqlite",
        ["CREATE TABLE f (x REAL)"],
        [("INSERT INTO f VALUES (?)", [(1.5,), (float("inf"),), (float("-inf"),), (None,)])],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "f", out_dir)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "f.parquet")
    assert tbl.schema.field("x").type == pa.float64()
    vals = tbl["x"].to_pylist()
    assert vals[0] == 1.5
    assert math.isinf(vals[1]) and vals[1] > 0
    assert math.isinf(vals[2]) and vals[2] < 0
    assert vals[3] is None


def test_without_rowid_special_columns_and_unicode(tmp_path: Path):
    db = _make_db(
        tmp_path / "special.sqlite",
        [
            (
                'CREATE TABLE kv ('
                '"key name" TEXT PRIMARY KEY, "val""1" TEXT, "from" INT'
                ') WITHOUT ROWID'
            )
        ],
        [
            (
                'INSERT INTO kv VALUES (?, ?, ?)',
                [("k1", "a\x00b", 1), ("k2", "é\nline2", None)],
            )
        ],
    )
    out_dir = tmp_path / "out"
    conn = s2p.open_sqlite_readonly(db)
    try:
        s2p.convert_table(conn, "kv", out_dir, chunk_size=1)
    finally:
        conn.close()

    tbl = pq.read_table(out_dir / "kv.parquet")
    assert tbl.column_names == ["key name", 'val"1', "from"]
    assert tbl.schema.field("from").type == pa.int64()
    assert tbl["key name"].to_pylist() == ["k1", "k2"]
    assert tbl['val"1'].to_pylist() == ["a\x00b", "é\nline2"]
    assert tbl["from"].to_pylist() == [1, None]
