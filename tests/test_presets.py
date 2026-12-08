import sqlite3

from src.presets import (
    get_asset_preset,
    get_benchmark_meta,
    resolve_pricing_asset_code,
)


def test_presets_cover_008163_008164_and_515450():
    p_a = get_asset_preset("008163")
    p_c = get_asset_preset("008164")
    p_etf = get_asset_preset("515450")

    assert p_a is not None
    assert p_a.display_code == "008163"
    assert p_a.pricing_asset_code == "515450"
    assert p_a.benchmark_code == "SPCLLHCP"
    assert p_a.valuation_source == "etf_holdings"
    assert p_a.valuation_etf_code == "515450"

    assert p_c is not None
    assert p_c.pricing_asset_code == "515450"
    assert p_c.benchmark_code == "SPCLLHCP"

    assert p_etf is not None
    assert p_etf.pricing_asset_code == "515450"
    assert p_etf.benchmark_code == "SPCLLHCP"


def test_get_benchmark_meta_is_case_insensitive():
    meta = get_benchmark_meta("spcllhcp")
    assert meta is not None
    assert meta.benchmark_code == "SPCLLHCP"
    assert meta.valuation_source == "etf_holdings"
    assert meta.valuation_etf_code == "515450"

    for csi_code, etf_code in (
        ("000922", "515180"),
        ("930955", "515100"),
        ("h30269", "512890"),
        ("000015", "510880"),
    ):
        csi_meta = get_benchmark_meta(csi_code)
        assert csi_meta is not None
        assert csi_meta.valuation_source == "csindex"
        assert csi_meta.valuation_etf_code == etf_code

    assert get_benchmark_meta("999999") is None


def test_resolve_pricing_asset_code_handles_dicts_and_sqlite_rows():
    assert resolve_pricing_asset_code({"asset_code": "515180"}) == "515180"
    assert resolve_pricing_asset_code({"asset_code": "008163", "pricing_asset_code": None}) == "008163"
    assert resolve_pricing_asset_code({"asset_code": "008163", "pricing_asset_code": "  "}) == "008163"
    assert resolve_pricing_asset_code({"asset_code": "008163", "pricing_asset_code": "515450"}) == "515450"

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE r (asset_code TEXT, pricing_asset_code TEXT)")
    conn.execute("INSERT INTO r VALUES ('008163', '515450')")
    conn.execute("INSERT INTO r VALUES ('515180', NULL)")
    rows = conn.execute("SELECT * FROM r").fetchall()
    assert resolve_pricing_asset_code(rows[0]) == "515450"
    assert resolve_pricing_asset_code(rows[1]) == "515180"
    conn.close()


def test_benchmark_methodology_revision_metadata():
    h30269 = get_benchmark_meta("H30269")
    sh000015 = get_benchmark_meta("000015")
    zz000922 = get_benchmark_meta("000922")
    assert h30269 is not None and h30269.methodology_revision_date == "2026-12-14"
    assert h30269.methodology_revision_note
    assert sh000015 is not None and sh000015.methodology_revision_date == "2026-12-14"
    assert sh000015.methodology_revision_note
    assert zz000922 is not None and zz000922.methodology_revision_date is None
