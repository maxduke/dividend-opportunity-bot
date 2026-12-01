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
