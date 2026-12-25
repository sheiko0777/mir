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
           "no_debt_check": "إذا لم تسدد الدين بنفسك، فراجع معاملات محفظتك.",
           "read": "وقت القراءة", "note": "معلومة وليست نصيحة مالية. قد يتحرك السعر أسرع من التنبيه."},
    "en": {"position": "Position", "level": "Level", "now": "The protocol can liquidate this position now.",
           "drop": "Liquidation becomes possible if the collateral value falls about {drop}%.",
           "no_debt": "The position has no debt.",
           "no_debt_check": "If you did not repay it yourself, check your wallet's transactions.",
           "read": "Read at", "note": "Information, not financial advice. Prices can move faster than alerts."},
}


REPLIES = {
    "ar": {
        "help": ("حارس المراكز يراقب مركزك في Aave V3 على Ethereum وArbitrum وBase وينبهك عند الاقتراب من التصفية.\n\n"
                 "/watch 0x… لبدء مراقبة عنوان\n/list لعرض الحالة الآن\n/unwatch 0x… لإيقاف المراقبة\n"
                 "/level danger أو critical أو watch لاختيار بداية التنبيه\n/lang ar أو en أو both للغة\n"
                 "/delete لحذف كل بياناتك\n\n"
                 "نحفظ رقم المحادثة والعناوين والإعدادات فقط. لا نطلب أبدًا مفتاحًا خاصًا أو عبارة استرداد.\n"
                 "التنبيه معلومة وليس نصيحة مالية، ولا يوجد ضمان بأنه يسبق التصفية."),
        "bad_address": "اكتب عنوان محفظة صحيحًا بعد الأمر، مثل: /watch 0x1234…",
        "secret": ("لا ترسل مفتاحًا خاصًا أو عبارة استرداد لأي أحد. إذا كان ما أرسلته مفتاحًا حقيقيًا، "
                   "فاحذف الرسالة وانقل أموالك إلى محفظة جديدة. البوت لم يحفظه."),
        "limit": "وصلت للحد الأقصى: {n} عناوين لكل محادثة.",
        "full": "البوت في مرحلة تجريبية ووصل لحده الأقصى. جرّب لاحقًا.",
        "watching": "بدأت المراقبة.", "stopped": "توقفت المراقبة.", "not_watched": "هذا العنوان ليس في قائمتك.",
        "empty": "لا توجد عناوين تحت المراقبة. ابدأ بـ /watch 0x…",
        "level_set": "التنبيه يبدأ الآن من مستوى: {level}.", "level_usage": "اكتب: /level danger أو critical أو watch",
        "lang_set": "تم حفظ اللغة.", "lang_usage": "اكتب: /lang ar أو en أو both",
        "deleted": "حُذفت كل بياناتك من البوت وتوقفت المراقبة.",
        "unknown": "أمر غير معروف. اكتب /help", "slow": "طلبات كثيرة. انتظر دقيقة ثم حاول.",
        "outside": "خارج نطاق التنبيه", "no_read": "تعذّرت القراءة الآن. الحالة غير معروفة.",
    },
    "en": {
        "help": ("Position Guardian watches your Aave V3 positions on Ethereum, Arbitrum and Base and alerts you when it gets close to "
                 "liquidation.\n\n/watch 0x… start watching an address\n/list show the state now\n"
                 "/unwatch 0x… stop watching\n/level danger, critical or watch: where alerts start\n"
                 "/lang ar, en or both\n/delete remove all your data\n\n"
                 "We store only the chat ID, the addresses and your settings. We never ask for a private key or "
                 "recovery phrase.\nAlerts are information, not financial advice, and are not guaranteed to arrive "
                 "before a liquidation."),
        "bad_address": "Send a valid wallet address after the command, for example: /watch 0x1234…",
        "secret": ("Never send a private key or recovery phrase to anyone. If that was a real one, delete the message "
                   "and move your funds to a new wallet. The bot did not store it."),
        "limit": "You have reached the limit of {n} addresses per chat.",
        "full": "The bot is in a trial and has reached its limit. Please try later.",
        "watching": "Watching started.", "stopped": "Watching stopped.", "not_watched": "That address is not on your list.",
        "empty": "No addresses are being watched. Start with /watch 0x…",
        "level_set": "Alerts now start at: {level}.", "level_usage": "Send: /level danger, critical or watch",
        "lang_set": "Language saved.", "lang_usage": "Send: /lang ar, en or both",
        "deleted": "All your data has been removed from the bot and watching has stopped.",
        "unknown": "Unknown command. Send /help", "slow": "Too many requests. Wait a minute and try again.",
        "outside": "outside the alert range", "no_read": "It cannot be read right now. The state is unknown.",
    },
}


def languages_for(setting: str) -> tuple:
    return LANGUAGES if setting == "both" else (setting,)


def reply(key: str, setting: str, **values) -> str:
    return "\n\n".join(REPLIES[lang][key].format(**values) for lang in languages_for(setting))


NOTICES = {
    "ar": {
        "liquidated": "تمت تصفية جزء من مركزك أو كله", "times": "عدد عمليات التصفية: {n}", "tx": "آخر معاملة: {url}",
        "review": "راجع مركزك الآن. إذا بقي عليه دين، فستستمر المراقبة.", "note": "معلومة وليست نصيحة مالية.",
        "interrupted": "كانت المراقبة متوقفة من {start} إلى {end}. لم يكن ممكنًا إرسال أي تنبيه في هذه الفترة.",
    },
    "en": {
        "liquidated": "Part or all of your position was liquidated", "times": "Number of liquidations: {n}",
        "tx": "Latest transaction: {url}",
        "review": "Check your position now. If it still has debt, watching continues.",
        "note": "Information, not financial advice.",
        "interrupted": "Monitoring was interrupted from {start} to {end}. No alerts could be sent in that time.",
    },
}


def liquidation(protocol: str, owner: str, tx_hash: str, count: int, setting: str,
                explorer: str = "https://etherscan.io/tx/") -> str:
    blocks = []
    for lang in languages_for(setting):
        n = NOTICES[lang]
        lines = [n["liquidated"], f"{TEXT[lang]['position']}: {protocol} {short_address(owner)}"]
        if count > 1:
            lines.append(n["times"].format(n=count))
        if re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
            lines.append(n["tx"].format(url=explorer + tx_hash))
        blocks.append("\n".join(lines + [n["review"], n["note"]]))
    return "\n\n".join(blocks)


def interruption(start: int, end: int, setting: str) -> str:
    return "\n\n".join(NOTICES[lang]["interrupted"].format(start=_stamp(start), end=_stamp(end))
                       for lang in languages_for(setting))


def level_reply(level: str, setting: str) -> str:
    return "\n\n".join(REPLIES[lang]["level_set"].format(level=LEVEL_NAMES[lang][level]) for lang in languages_for(setting))


def render_status(assessment: Assessment, protocol: str, owner: str, observed_at: Optional[int], setting: str) -> str:
    """The state of one position on request. States a distance, never that it is safe."""
    blocks = []
    for lang in languages_for(setting):
        t, r = TEXT[lang], REPLIES[lang]
        lines = [f"{t['position']}: {protocol} {short_address(owner)}"]
        if not assessment.known:
            lines.append(r["no_read"])
        elif assessment.level == LEVEL_NO_DEBT:
            lines.append(t["no_debt"])
        else:
            lines.append(f"{t['level']}: {LEVEL_NAMES[lang].get(assessment.level, r['outside'])}")
            lines.append(t["now"] if assessment.level == LEVEL_LIQUIDATABLE
                         else t["drop"].format(drop=price_drop_percent(assessment)))
        if observed_at is not None:
            lines.append(f"{t['read']}: {_stamp(observed_at)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _stamp(observed_at: int) -> str:
    return datetime.fromtimestamp(observed_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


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
            if alert == ALERT_RECOVERED:
                lines.append(t["no_debt_check"])
        elif assessment.distance_bps is not None:
            lines.append(t["drop"].format(drop=price_drop_percent(assessment)))
    if observed_at is not None:
        lines.append(f"{t['read']}: {_stamp(observed_at)}")
    lines.append(t["note"])
    return "\n".join(lines)


def render_both(alert: str, assessment: Assessment, protocol: str, owner: str,
                observed_at: Optional[int]) -> str:
    """Arabic then English in one message, for users who have not chosen a language."""
    return "\n\n".join(render(alert, assessment, protocol, owner, observed_at, lang) for lang in LANGUAGES)
