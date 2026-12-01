"""V1 scoring buckets; keep thresholds in one place.

Weights and thresholds are intentionally frozen until historical replay is
reviewed; this PR does not tune scoring.
"""

MA200_BUCKETS = (
    (">", 0.10, 0),
    (">=", 0.05, 2),
    (">=", 0.0, 5),
    (">=", -0.05, 10),
    (">", -0.10, 15),
    (">=", float("-inf"), 20),
)

DRAWDOWN_BUCKETS = (
    (0.05, 0),
    (0.10, 2),
    (0.15, 4),
    (0.20, 6),
    (0.25, 8),
)

DIVIDEND_YIELD_BUCKETS = (
    (3.5, 0),
    (4.0, 6),
    (4.5, 12),
    (5.0, 18),
    (5.5, 24),
)

SPREAD_BUCKETS = (
    (1.5, 0),
    (2.0, 4),
    (2.5, 8),
    (3.0, 12),
    (3.5, 16),
)

RSI_BUCKETS = (
    (70, 0),
    (60, 2),
    (50, 4),
    (40, 8),
    (30, 12),
    (20, 16),
)

OPPORTUNITY_LEVELS = (
    (0, "NEUTRAL", "⚪"),
    (45, "WATCH", "🟡"),
    (60, "MODERATE", "🟢"),
    (75, "STRONG", "🟢"),
    (85, "RARE", "🔥"),
)

# --- V2 enhanced scoring buckets (6 orthogonal factors: 45 valuation + 25 MA200 + 20 RSI14 + 10 crowding) ---

V2_DIVIDEND_YIELD_BUCKETS = (
    (3.0, 0),
    (3.5, 4),
    (4.0, 8),
    (4.5, 12),
    (5.0, 16),
)

V2_SPREAD_BUCKETS = (
    (1.2, 0),
    (1.8, 3),
    (2.4, 6),
    (3.0, 10),
    (3.5, 13),
)

V2_RATIO_BUCKETS = (
    (1.5, 0),
    (1.8, 3),
    (2.2, 6),
    (2.6, 10),
    (3.0, 13),
)

V2_PB_BUCKETS = (
    (1.5, 0),
    (1.2, 2),
    (1.0, 5),
    (0.85, 8),
)

V2_MA200_BUCKETS = (
    (">", 0.10, 0),
    (">=", 0.05, 3),
    (">=", 0.0, 7),
    (">=", -0.05, 13),
    (">", -0.10, 20),
    (">=", float("-inf"), 25),
)

V2_RSI14_BUCKETS = (
    (65, 0),
    (55, 4),
    (45, 8),
    (35, 14),
    (28, 18),
)

V2_CROWDING_BUCKETS = (
    (1.35, 0),
    (1.10, 2),
    (0.90, 5),
    (0.75, 8),
)

CROWDING_OVERHEAT_THRESHOLD = 1.60
CROWDING_ELEVATED_THRESHOLD = 1.30
CROWDING_LOW_THRESHOLD = 0.85
V2_MIN_VALUATION_SCORE_FOR_OPPORTUNITY = 18.0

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
