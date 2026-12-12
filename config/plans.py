"""
Song credits per plan. Change the numbers here (or override them with the
env vars) — nothing else needs to change.

Every limit is counted on the server. A subscriber's count resets when their
App Store billing period renews (the period start comes from RevenueCat).
"""
import os

# RevenueCat product id -> plan. Products not listed fall back to "monthly".
PLAN_BY_PRODUCT = {
    "musician.weekly_pro": "weekly",
    "musician.monthly_pro": "monthly",
}

# Songs per billing period
SONG_QUOTA = {
    "weekly": int(os.getenv("SONG_QUOTA_WEEKLY", "7")),
    "monthly": int(os.getenv("SONG_QUOTA_MONTHLY", "30")),
}

# AI canvas videos per billing period (each one is a paid Kling video)
CANVAS_QUOTA = {
    "weekly": int(os.getenv("CANVAS_QUOTA_WEEKLY", "2")),
    "monthly": int(os.getenv("CANVAS_QUOTA_MONTHLY", "5")),
}

# One-time free song every account gets (an in-app grant, not a store trial)
FREE_SONG_SECONDS = int(os.getenv("FREE_SONG_SECONDS", "30"))
