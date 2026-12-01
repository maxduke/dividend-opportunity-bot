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

# --- V2 enhanced scoring buckets (total 100 = 45 valuation + 25 long-term + 15 tactical + 15 crowding/RS) ---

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
    (">=", 0.05, 2),
    (">=", 0.0, 4),
    (">=", -0.05, 8),
    (">", -0.10, 12),
    (">=", float("-inf"), 15),
)

V2_DRAWDOWN_BUCKETS = (
    (0.05, 0),
    (0.10, 1),
    (0.15, 2),
    (0.20, 3),
    (0.25, 4),
)

V2_MA60_BUCKETS = (
    (">", 0.05, 0),
    (">=", 0.0, 1),
    (">=", -0.03, 2),
    (">=", -0.06, 4),
    (">=", float("-inf"), 5),
)

V2_RSI14_BUCKETS = (
    (65, 0),
    (55, 2),
    (45, 4),
    (35, 7),
    (28, 9),
)

V2_RSI6_BUCKETS = (
    (70, 0),
    (55, 1),
    (40, 2),
    (30, 3),
    (20, 4),
)

V2_CROWDING_BUCKETS = (
    (1.35, 0),
    (1.10, 2),
    (0.90, 5),
    (0.75, 8),
)

V2_RS60_BUCKETS = (
    (0.08, 0),
    (0.02, 1),
    (-0.03, 2),
    (-0.08, 4),
)

CROWDING_OVERHEAT_THRESHOLD = 1.60
CROWDING_ELEVATED_THRESHOLD = 1.30
CROWDING_LOW_THRESHOLD = 0.85
V2_MIN_VALUATION_SCORE_FOR_OPPORTUNITY = 18.0
