"""Offline provider compatibility smoke tests.

Verify that every AKShare API symbol referenced by ``src/`` and ``scripts/``
still exists on the installed ``akshare`` package, accepts the keyword
arguments used by our callers, and that ``akshare-proxy-patch`` imports and
patches cleanly under the locked dependencies.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
import subprocess
import sys

import akshare as ak
import akshare_proxy_patch

from src import data_fetcher

ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_KWARGS: dict[str, tuple[str, ...]] = {
    "stock_zh_a_hist_em": ("symbol", "period", "start_date", "end_date", "adjust"),
    "stock_zh_a_hist_sina": ("symbol", "start_date", "end_date", "adjust"),
    "stock_zh_a_hist_min_sina": ("symbol", "period"),
    "index_zh_daily_sina": ("symbol",),
    "index_value_csindex": ("symbol",),
    "index_hist_csindex": ("symbol", "start_date", "end_date"),
    "stock_zh_a_hist_tx": ("symbol", "start_date", "end_date", "adjust"),
    "fund_etf_dividend_sina": ("symbol",),
    "calendar_trade_date_hist_sina": (),
    "fund_etf_hist_em": ("symbol", "period", "start_date", "end_date", "adjust"),
    "fund_etf_hist_sina": ("symbol",),
    "stock_individual_info_em": ("symbol",),
    "fund_name_em": (),
    "fund_portfolio_hold_em": ("symbol", "date"),
    "bond_china_yield": ("start_date", "end_date"),
    "bond_gb_zh_sina": ("symbol",),
    "fund_open_fund_info_em": ("symbol", "indicator"),
}


def _collect_referenced_akshare_apis() -> set[str]:
    names: set[str] = set()
    for folder in (ROOT / "src", ROOT / "scripts"):
        for path in sorted(folder.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            ak_aliases = {"akshare"}
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "akshare":
                            ak_aliases.add(alias.asname or "akshare")
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in ak_aliases
                ):
                    names.add(node.attr)
    names.update(data_fetcher._EASTMONEY_PROXY_FUNCTIONS)
    return names


def test_all_referenced_akshare_apis_exist_and_are_callable():
    referenced = _collect_referenced_akshare_apis()
    assert referenced == set(_EXPECTED_KWARGS)
    missing = [name for name in sorted(referenced) if not callable(getattr(ak, name, None))]
    assert missing == [], f"Missing or non-callable AKShare APIs: {missing}"


def test_akshare_called_signatures_accept_expected_kwargs():
    for func_name, kwargs in _EXPECTED_KWARGS.items():
        func = getattr(ak, func_name)
        sig = inspect.signature(func)
        bound = sig.bind_partial(**{key: "dummy" for key in kwargs})
        assert set(bound.arguments) == set(kwargs)
        # Ensure calling with only our kwargs leaves no unfulfilled required params.
        unfulfilled = [
            param.name
            for param in sig.parameters.values()
            if param.name not in kwargs
            and param.default is inspect.Parameter.empty
            and param.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ]
        assert unfulfilled == [], f"{func_name} requires unpassed args: {unfulfilled}"


def test_akshare_proxy_patch_imports_and_matches_bootstrap_signature():
    sig = inspect.signature(akshare_proxy_patch.install_patch)
    sig.bind_partial(
        "127.0.0.1",
        auth_token="dummy",
        retry=1,
        hook_domains=["push2.eastmoney.com"],
        fast=False,
    )

    script = (
        "import requests, akshare_proxy_patch\n"
        "akshare_proxy_patch.install_patch("
        "'127.0.0.1', auth_token='dummy', retry=1, "
        "hook_domains=['push2.eastmoney.com'], fast=False)\n"
        "import akshare as ak\n"
        "assert hasattr(requests, '_OriginalSession')\n"
        "assert callable(ak.stock_zh_a_hist_em)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
