"""Editable launch catalog. Prices are configuration, not claims of a live payment service."""

PLANS = {
    "hour": {
        "id": "hour", "name": "冲刺 1 小时", "minutes": 60, "valid_days": 1,
        "price_cents": 1690, "original_cents": 2600, "description": "面试前快速冲刺，全功能可用",
    },
    "day": {
        "id": "day", "name": "全天强化包", "minutes": 480, "valid_days": 1,
        "price_cents": 2990, "original_cents": 3980, "description": "8 小时额度，适合多场面试与复盘",
    },
    "week": {
        "id": "week", "name": "一周进阶版", "minutes": 1800, "valid_days": 7,
        "price_cents": 6900, "original_cents": 9080, "description": "30 小时额度，含多设备会话迁移能力预留",
    },
    "month": {
        "id": "month", "name": "月度专业版", "minutes": 6000, "valid_days": 30,
        "price_cents": 12900, "original_cents": 15900, "description": "100 小时额度，适合完整求职周期",
    },
}
TRIAL_MINUTES = 15


def public_plans():
    return [{**plan, "price": plan["price_cents"] / 100, "original_price": plan["original_cents"] / 100}
            for plan in PLANS.values()]
