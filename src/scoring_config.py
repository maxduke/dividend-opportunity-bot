"""Unified 6-factor orthogonal scoring thresholds and gates.

Total 100 = 45 valuation (20 DY + 15 spread/ratio + 10 PB)
          + 25 MA200 + 20 RSI14 + 10 crowding.
"""

DIVIDEND_YIELD_BUCKETS = (
    (3.0, 0),
    (3.5, 4),
    (4.0, 8),
    (4.5, 12),
    (5.0, 16),
)

SPREAD_BUCKETS = (
    (1.2, 0),
    (1.8, 3),
    (2.4, 6),
    (3.0, 10),
    (3.5, 13),
)

RATIO_BUCKETS = (
    (1.5, 0),
    (1.8, 3),
    (2.2, 6),
    (2.6, 10),
    (3.0, 13),
)

PB_BUCKETS = (
    (1.5, 0),
    (1.2, 2),
    (1.0, 5),
    (0.85, 8),
)

MA200_BUCKETS = (
    (">", 0.10, 0),
    (">=", 0.05, 3),
    (">=", 0.0, 7),
    (">=", -0.05, 13),
    (">", -0.10, 20),
    (">=", float("-inf"), 25),
)

RSI14_BUCKETS = (
    (65, 0),
    (55, 4),
    (45, 8),
    (35, 14),
    (28, 18),
)

CROWDING_BUCKETS = (
    (1.35, 0),
    (1.10, 2),
    (0.90, 5),
    (0.75, 8),
)

OPPORTUNITY_LEVELS = (
    (0, "NEUTRAL", "⚪"),
    (45, "WATCH", "🟡"),
    (60, "MODERATE", "🟢"),
    (75, "STRONG", "🟢"),
    (85, "RARE", "🔥"),
)

CROWDING_OVERHEAT_THRESHOLD = 1.60
CROWDING_ELEVATED_THRESHOLD = 1.30
CROWDING_LOW_THRESHOLD = 0.85
DEFAULT_MIN_VALUATION_SCORE = 18.0

SMART_DCA_MULTIPLIERS = {
    "NEUTRAL": 0.5,
    "WATCH": 1.0,
    "MODERATE": 1.5,
    "STRONG": 2.0,
    "RARE": 3.0,
}

HIGH_RISK_VALUATION_SCORE_MAX = 10.0
HIGH_RISK_DY_PERCENTILE_MAX = 0.15
HIGH_RISK_MA200_DEVIATION_MIN = 0.10
HIGH_RISK_OVERVALUED_TOTAL_SCORE_MAX = 25.0
HIGH_RISK_TREND_Z_MIN = 1.0
TREND_CHANNEL_MAX_SESSIONS = 1260

# --- Drawdown diagnostics & candidate scoring (Phase 1 / Phase 2) ---
DRAWDOWN_FEATURE_VERSION = "dd_v1"
DRAWDOWN_SHADOW_MODEL_ID = "v2_dd_15_10_v1"
DRAWDOWN_WINDOWS = (60, 120, 252)
DRAWDOWN_MDD_3Y_WINDOW = 756
DRAWDOWN_MDD_5Y_WINDOW = 1260
DRAWDOWN_REF_TARGET_OBS = 756
DRAWDOWN_REF_MIN_OBS = 504
DRAWDOWN_REF_MIN_SPAN_YEARS = 2.0
DRAWDOWN_TIE_TOLERANCE = 1e-10
DRAWDOWN_ZERO_TOLERANCE = 1e-10

# q in [0, 0.30) -> 0, [0.30, 0.50) -> 2, [0.50, 0.70) -> 4,
# [0.70, 0.85) -> 6, [0.85, 0.95) -> 8, [0.95, 1.0] -> 10.
DRAWDOWN_PERCENTILE_BUCKETS = (
    (0.30, 0.0),
    (0.50, 2.0),
    (0.70, 4.0),
    (0.85, 6.0),
    (0.95, 8.0),
)

DRAWDOWN_CANDIDATE_MODELS = {
    "v2_dd_20_5_v1": {
        "alias": "DD05",
        "ma200_weight": 20.0,
        "dd_weight": 5.0,
        "promotable": True,
    },
    "v2_dd_15_10_v1": {
        "alias": "DD10",
        "ma200_weight": 15.0,
        "dd_weight": 10.0,
        "promotable": True,
    },
    "v2_dd_10_15_v1": {
        "alias": "DD15",
        "ma200_weight": 10.0,
        "dd_weight": 15.0,
        "promotable": True,
    },
    "v2_dd_0_25_v1": {
        "alias": "DD25",
        "ma200_weight": 0.0,
        "dd_weight": 25.0,
        "promotable": False,
    },
}
