"""Alert texts in Arabic and English. Pure functions, no network.

Every message says what was read, when, and that it is information rather than
advice. No message says that a position is safe.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from services.guardian.risk import (
    ALERT_DATA_RESTORED, ALERT_DATA_UNAVAILABLE, ALERT_ESCALATED, ALERT_RECOVERED, ALERT_REMINDER,
    ALERT_WORSENED, LEVEL_CRITICAL, LEVEL_DANGER, LEVEL_LIQUIDATABLE, LEVEL_NO_DEBT,
    LEVEL_WATCH, Assessment, price_drop_percent,
)

LANGUAGES = ("ar", "en")

LEVEL_NAMES = {
    "ar": {LEVEL_WATCH: "مراقبة", LEVEL_DANGER: "خطر", LEVEL_CRITICAL: "حرج", LEVEL_LIQUIDATABLE: "قابل للتصفية الآن"},
    "en": {LEVEL_WATCH: "watch", LEVEL_DANGER: "danger", LEVEL_CRITICAL: "critical",
           LEVEL_LIQUIDATABLE: "can be liquidated now"},
}

HEADLINES = {
    "ar": {
        ALERT_ESCALATED: "تنبيه: مركزك أصبح أقرب للتصفية",
        ALERT_WORSENED: "تنبيه: المسافة للتصفية قلّت إلى النصف أو أكثر",
        ALERT_REMINDER: "تذكير يومي: مركزك ما زال قريبًا من التصفية",
        ALERT_RECOVERED: "مركزك ابتعد عن نطاق التنبيه",
        ALERT_DATA_UNAVAILABLE: "تعذّرت قراءة مركزك. لا نعرف حالته الآن، فراجعه بنفسك",
        ALERT_DATA_RESTORED: "عادت قراءة مركزك",
    },
    "en": {
        ALERT_ESCALATED: "Alert: your position is closer to liquidation",
        ALERT_WORSENED: "Alert: the distance to liquidation has at least halved",
        ALERT_REMINDER: "Daily reminder: your position is still close to liquidation",
        ALERT_RECOVERED: "Your position has moved out of the alert range",
        ALERT_DATA_UNAVAILABLE: "We cannot read your position. Its state is unknown right now, so please check it yourself",
        ALERT_DATA_RESTORED: "We can read your position again",
    },
}

TEXT = {
    "ar": {"position": "المركز", "level": "المستوى", "now": "يمكن للبروتوكول تصفية المركز الآن.",
           "drop": "تصبح التصفية ممكنة إذا هبطت قيمة الضمان نحو {drop}%.", "no_debt": "لا يوجد دين على المركز.",
           "read": "وقت القراءة", "note": "معلومة وليست نصيحة مالية. قد يتحرك السعر أسرع من التنبيه."},
    "en": {"position": "Position", "level": "Level", "now": "The protocol can liquidate this position now.",
           "drop": "Liquidation becomes possible if the collateral value falls about {drop}%.",
           "no_debt": "The position has no debt.",
           "read": "Read at", "note": "Information, not financial advice. Prices can move faster than alerts."},
}


def short_address(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}" if re.fullmatch(r"0x[0-9a-fA-F]{40}", address) else address


def render(alert: str, assessment: Assessment, protocol: str, owner: str,
           observed_at: Optional[int], language: str) -> str:
    """Plain text for one alert in one language."""
    if language not in LANGUAGES:
        raise ValueError("language must be 'ar' or 'en'")
    t = TEXT[language]
    lines = [HEADLINES[language][alert], f"{t['position']}: {protocol} {short_address(owner)}"]
    if assessment.known:
        name = LEVEL_NAMES[language].get(assessment.level)
        if name:
            lines.append(f"{t['level']}: {name}")
        if assessment.level == LEVEL_LIQUIDATABLE:
            lines.append(t["now"])
        elif assessment.level == LEVEL_NO_DEBT:
            lines.append(t["no_debt"])
        elif assessment.distance_bps is not None:
            lines.append(t["drop"].format(drop=price_drop_percent(assessment)))
    if observed_at is not None:
        stamp = datetime.fromtimestamp(observed_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"{t['read']}: {stamp}")
    lines.append(t["note"])
    return "\n".join(lines)


def render_both(alert: str, assessment: Assessment, protocol: str, owner: str,
                observed_at: Optional[int]) -> str:
    """Arabic then English in one message, for users who have not chosen a language."""
    return "\n\n".join(render(alert, assessment, protocol, owner, observed_at, lang) for lang in LANGUAGES)
