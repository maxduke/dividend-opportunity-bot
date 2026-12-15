"""Verified asset-proxy-benchmark registry for dividend opportunity monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class BenchmarkMeta:
    """Metadata describing how a valuation benchmark is sourced."""

    benchmark_code: str
    benchmark_name: str
    valuation_source: str
    valuation_etf_code: Optional[str] = None
    methodology_revision_date: Optional[str] = None
    methodology_revision_note: Optional[str] = None


@dataclass(frozen=True)
class AssetPreset:
    """Verified pairing between a tradable/display asset, proxy ETF, and benchmark."""

    display_code: str
    display_name: str
    pricing_asset_code: str
    pricing_asset_name: str
    benchmark_code: str
    benchmark_name: str
    valuation_source: str
    valuation_etf_code: Optional[str] = None
    methodology_revision_date: Optional[str] = None
    methodology_revision_note: Optional[str] = None


BENCHMARK_REGISTRY: dict[str, BenchmarkMeta] = {
    "SPCLLHCP": BenchmarkMeta(
        benchmark_code="SPCLLHCP",
        benchmark_name="标普中国A股大盘红利低波50",
        valuation_source="etf_holdings",
        valuation_etf_code="515450",
    ),
    "000922": BenchmarkMeta(
        benchmark_code="000922",
        benchmark_name="中证红利",
        valuation_source="csindex",
        valuation_etf_code="515180",
    ),
    "930955": BenchmarkMeta(
        benchmark_code="930955",
        benchmark_name="红利低波100",
        valuation_source="csindex",
        valuation_etf_code="515100",
    ),
    "H30269": BenchmarkMeta(
        benchmark_code="H30269",
        benchmark_name="红利低波",
        valuation_source="csindex",
        valuation_etf_code="512890",
        methodology_revision_date="2026-12-14",
        methodology_revision_note=(
            "该基准已于 2026-12-14 实施编制方案修订（优化股利支付率选样并新增市值/成交额权重上限）；"
            "历史估值分位及四季报持仓披露前的 PB 估算存在过渡期口径差异，请结合绝对估值参考"
        ),
    ),
    "000015": BenchmarkMeta(
        benchmark_code="000015",
        benchmark_name="上证红利",
        valuation_source="csindex",
        valuation_etf_code="510880",
        methodology_revision_date="2026-12-14",
        methodology_revision_note=(
            "该基准已于 2026-12-14 实施编制方案修订（新增市值/成交额可投资权重上限）；"
            "历史估值分位及四季报持仓披露前的 PB 估算存在过渡期口径差异，请结合绝对估值参考"
        ),
    ),
}


ASSET_PRESETS: dict[str, AssetPreset] = {
    "008163": AssetPreset(
        display_code="008163",
        display_name="南方标普红利低波50ETF联接A",
        pricing_asset_code="515450",
        pricing_asset_name="红利低波50ETF南方",
        benchmark_code="SPCLLHCP",
        benchmark_name="标普中国A股大盘红利低波50",
        valuation_source="etf_holdings",
        valuation_etf_code="515450",
    ),
    "008164": AssetPreset(
        display_code="008164",
        display_name="南方标普红利低波50ETF联接C",
        pricing_asset_code="515450",
        pricing_asset_name="红利低波50ETF南方",
        benchmark_code="SPCLLHCP",
        benchmark_name="标普中国A股大盘红利低波50",
        valuation_source="etf_holdings",
        valuation_etf_code="515450",
    ),
    "515450": AssetPreset(
        display_code="515450",
        display_name="红利低波50ETF南方",
        pricing_asset_code="515450",
        pricing_asset_name="红利低波50ETF南方",
        benchmark_code="SPCLLHCP",
        benchmark_name="标普中国A股大盘红利低波50",
        valuation_source="etf_holdings",
        valuation_etf_code="515450",
    ),
    "515180": AssetPreset(
        display_code="515180",
        display_name="易方达中证红利ETF",
        pricing_asset_code="515180",
        pricing_asset_name="易方达中证红利ETF",
        benchmark_code="000922",
        benchmark_name="中证红利",
        valuation_source="csindex",
    ),
    "512890": AssetPreset(
        display_code="512890",
        display_name="华泰柏瑞红利低波ETF",
        pricing_asset_code="512890",
        pricing_asset_name="华泰柏瑞红利低波ETF",
        benchmark_code="H30269",
        benchmark_name="红利低波",
        valuation_source="csindex",
    ),
    "515100": AssetPreset(
        display_code="515100",
        display_name="景顺长城中证红利低波100ETF",
        pricing_asset_code="515100",
        pricing_asset_name="景顺长城中证红利低波100ETF",
        benchmark_code="930955",
        benchmark_name="红利低波100",
        valuation_source="csindex",
    ),
    "510880": AssetPreset(
        display_code="510880",
        display_name="华泰柏瑞上证红利ETF",
        pricing_asset_code="510880",
        pricing_asset_name="华泰柏瑞上证红利ETF",
        benchmark_code="000015",
        benchmark_name="上证红利",
        valuation_source="csindex",
    ),
}


def get_asset_preset(code: str) -> Optional[AssetPreset]:
    """Return the verified preset for an asset code, if present."""
    if not code:
        return None
    return ASSET_PRESETS.get(str(code).strip())


def get_benchmark_meta(benchmark_code: str) -> Optional[BenchmarkMeta]:
    """Return benchmark sourcing metadata (case-insensitive)."""
    if not benchmark_code:
        return None
    return BENCHMARK_REGISTRY.get(str(benchmark_code).strip().upper())


def resolve_pricing_asset_code(rule) -> str:
    """Resolve the underlying tradable asset code used for price/technical metrics."""
    pricing_code = None
    try:
        pricing_code = rule["pricing_asset_code"]
    except (KeyError, IndexError, TypeError):
        pricing_code = None
    if pricing_code is not None:
        text = str(pricing_code).strip()
        if text:
            return text
    return str(rule["asset_code"]).strip()
