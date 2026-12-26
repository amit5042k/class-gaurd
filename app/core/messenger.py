"""Decides who gets which message, keeps the waiting ones in the database and sends
them one after the other in a thread of its own.

Staff get alerts. Parents get a message when their child arrived (if switched on) or
is absent (only when somebody at school has checked the list and pressed Send). A
parent gets nothing unless the school noted that they agreed."""
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

from app.config import Config
from app.core import message_channels as mc
from app.core.security import decrypt_secret, encrypt_secret
from app.core.telegram_bot import TelegramBot, chats_of, forget_chat

logger = logging.getLogger(__name__)

WAITING, SENT, FAILED, EXPIRED = "waiting", "sent", "failed", "expired"
ALERT, ARRIVAL, ABSENT, TEST = "alert", "arrival", "absent", "test"
LIFETIME_MIN = {ALERT: 60, ARRIVAL: 120, ABSENT: 240, TEST: 10}
RETRY_S = (30, 120, 600, 1800)
FIELDS = ("name", "class", "time", "date", "school", "roll")
PARENT_TEXTS = {                   # what parents get, unless the school writes its own
    "en": {ARRIVAL: "{school}: {name} ({class}) arrived at school at {time}.",
           ABSENT: "{school}: {name} ({class}) is absent today, {date}. If you did not know "
                   "this, please call the school."},
    "hi": {ARRIVAL: "{school}: {name} ({class}) {time} बजे स्कूल पहुँचे।",
           ABSENT: "{school}: {name} ({class}) आज, {date}, अनुपस्थित हैं। यदि आपको इसकी जानकारी नहीं "
                   "थी, तो कृपया स्कूल को फ़ोन करें।"},
    "pa": {ARRIVAL: "{school}: {name} ({class}) {time} ਵਜੇ ਸਕੂਲ ਪਹੁੰਚੇ।",
           ABSENT: "{school}: {name} ({class}) ਅੱਜ, {date}, ਗੈਰਹਾਜ਼ਰ ਹਨ। ਜੇ ਤੁਹਾਨੂੰ ਇਸ ਬਾਰੇ ਪਤਾ ਨਹੀਂ ਸੀ, "
                   "ਤਾਂ ਕਿਰਪਾ ਕਰਕੇ ਸਕੂਲ ਨੂੰ ਫ਼ੋਨ ਕਰੋ।"},
}
DEFAULTS = {
    "country": "91",
    "accounts": {},                    # channel -> {"provider": ..., fields...}
    "staff": [],                       # see staff_entry()
    "repeat_min": 10,                  # the same alert to the same person
    "daily_limit": 1500,               # SMS and WhatsApp cost money
    "parents": {
        "channel": "", "arrival": False, "language": "en",
        "arrival_text": PARENT_TEXTS["en"][ARRIVAL],
        "arrival_template": "", "arrival_values": "name, time",
        "absent_text": PARENT_TEXTS["en"][ABSENT],
        "absent_template": "", "absent_values": "name, date"},
}


def settings() -> Dict:
    """The saved settings with everything missing filled in."""
    saved = Config.MESSAGING or {}
    out = {**DEFAULTS, **saved}
    out["parents"] = {**DEFAULTS["parents"], **(saved.get("parents") or {})}
    return out


def save(new: Dict):
    Config.MESSAGING = new
    Config.save_settings()


def account(channel: str) -> Dict:
    """Account data with the secrets readable. Never log this."""
    raw = dict(settings()["accounts"].get(channel) or {})
    for f in mc.provider(channel, raw).fields:
        if f.secret:
            raw[f.key] = decrypt_secret(raw.get(f.key))
    return raw


def store_account(channel: str, data: Dict):
    s = settings()
    data = dict(data)
    for f in mc.provider(channel, data).fields:
        if f.secret:
            data[f.key] = encrypt_secret(data.get(f.key))
    s["accounts"] = {**s["accounts"], channel: data}
    save(s)


def channels_ready() -> List[str]:
    return [c for c in mc.PROVIDERS if mc.is_set_up(c, account(c))]


def staff_entry(name: str, channel: str, to: str, serious_only: bool = True,
                photo: bool = False, start: str = "00:00", end: str = "23:59") -> Dict:
    return {"name": name.strip(), "channel": channel, "to": to.strip(),
            "serious_only": serious_only, "photo": photo, "start": start, "end": end}


def fill(text: str, values: Dict[str, str]) -> str:
    for k in FIELDS:
        text = text.replace("{" + k + "}", values.get(k, ""))
    return " ".join(text.replace("()", "").split())


def _in_hours(entry: Dict, now: datetime) -> bool:
    start, end, t = entry.get("start", "00:00"), entry.get("end", "23:59"), f"{now:%H:%M}"
    return start <= t <= end if start <= end else (t >= start or t <= end)     # over midnight


class Messenger(threading.Thread):
    def __init__(self, db, on_change: Callable[[], None] = lambda: None):
        super().__init__(name="messenger", daemon=True)
        self.db, self._on_change = db, on_change
        self._wake, self._ending = threading.Event(), False
        self._alert_sent: Dict[tuple, float] = {}
        self._pause: Dict[str, float] = {}             # channel -> not before
        self.bot = TelegramBot(db, lambda: account(mc.TELEGRAM),
                               lambda: settings()["parents"]["channel"] == mc.TELEGRAM,
                               lambda: settings()["parents"].get("language", "en"))

    # ------------------------------------------------------------------ queue
    def _put(self, kind, channel, to, name, text, key=None, subject="", values=(),
             template="", picture="") -> bool:
        """Add a message. False when the same one (key) was added before."""
        from app.models import Message
        s = self.db.get_session()
        try:
            if key and s.query(Message.id).filter_by(key=key).first():
                return False
            s.add(Message(kind=kind, channel=channel, recipient=to, name=name, text=text,
                          key=key, subject=subject, template=template, picture=picture,
                          values_json=json.dumps(list(values), ensure_ascii=False),
                          status=WAITING, created_at=datetime.now(), next_try=datetime.now()))
            s.commit()
        finally:
            s.close()
        self._wake.set()
        self._on_change()
        return True

    def on_alert(self, alert: Dict, now: Optional[datetime] = None) -> int:
        """An alert of the app: tell the staff who want to know. Returns how many."""
        now, n, s = now or datetime.now(), 0, settings()
        for e in s["staff"]:
            if e.get("serious_only", True) and alert.get("severity") != "high":
                continue
            if not _in_hours(e, now) or not mc.is_set_up(e["channel"], account(e["channel"])):
                continue
            key = (e["channel"], e["to"], alert.get("type"), alert.get("camera_id"))
            last = self._alert_sent.get(key)
            if last is not None and time.monotonic() - last < 60 * float(s["repeat_min"]):
                continue
            self._alert_sent[key] = time.monotonic()
            when = alert.get("time") or now
            text = f"{alert.get('description') or alert.get('type')} ({when:%d %b, %H:%M})"
            n += self._put(ALERT, e["channel"], e["to"], e["name"], text,
                           subject=f"ClassGuard: {alert.get('type', 'Alert')}", values=[text],
                           template=e.get("template", ""),
                           picture=alert.get("snapshot") or "" if e.get("photo") else "")
        return n

    # ---------------------------------------------------------------- parents
    @staticmethod
    def parent_contacts(person, channel: str) -> List[str]:
        """Where the parents can be reached (empty = not, or they did not agree)."""
        if not person.notify_parent or not channel:
            return []
        if channel == mc.TELEGRAM:
            return [str(c["id"]) for c in chats_of(person)]
        to = person.parent_email if channel == mc.EMAIL else person.parent_phone
        return [to] if to else []

    def _to_parent(self, kind: str, person, when: datetime) -> bool:
        p = settings()["parents"]
        contacts = self.parent_contacts(person, p["channel"])
        if not contacts or p["channel"] not in channels_ready():
            return False
        values = {"name": person.name, "class": person.department or "", "roll":
                  person.employee_id or "", "time": f"{when:%H:%M}", "date": f"{when:%d %b %Y}",
                  "school": Config.SCHOOL_NAME or "School"}
        order = [k.strip() for k in p[f"{kind}_values"].split(",") if k.strip() in FIELDS]
        # Father and mother can both be connected: the second key gets a number.
        key = f"{kind}:{person.id}:{when:%Y-%m-%d}"
        sent = [self._put(kind, p["channel"], to, person.parent_name or person.name,
                          fill(p[f"{kind}_text"], values), f"{key}#{n}" if n else key,
                          Config.SCHOOL_NAME or "School", [values[k] for k in order],
                          p[f"{kind}_template"]) for n, to in enumerate(contacts)]
        return any(sent)

    def on_arrival(self, event: Dict) -> bool:
        from app.core.school_calendar import is_student
        from app.models import Person
        if event.get("type") != "check_in" or not settings()["parents"]["arrival"]:
            return False
        s = self.db.get_session()
        try:
            p = s.get(Person, event["person_id"])
            return bool(p and is_student(p.role) and
                        self._to_parent(ARRIVAL, p, event["time"]))
        finally:
            s.close()

    def absent_list(self, day: date, department: str = None) -> List[Dict]:
        """Absent students of the day: who can be informed, and who has been already."""
        from app.core.attendance_engine import STATUS_ABSENT, AttendanceEngine
        from app.core.school_calendar import is_student
        from app.models import Message, Person
        channel = settings()["parents"]["channel"]
        s = self.db.get_session()
        try:
            told = {k for (k,) in s.query(Message.key).filter(
                Message.key.like(f"{ABSENT}:%:{day:%Y-%m-%d}"))}
            out = []
            for r in AttendanceEngine.get_report(s, day.isoformat(), department=department):
                if r["status"] != STATUS_ABSENT or not is_student(r["role"]):
                    continue
                p = s.get(Person, r["person_id"])
                contacts = self.parent_contacts(p, channel)
                to = "" if not contacts else contacts[0] if channel != mc.TELEGRAM else \
                    ", ".join(c.get("name") or "Telegram" for c in chats_of(p))
                why = "" if to else "not connected yet" if channel == mc.TELEGRAM else \
                    "no consent" if not p.notify_parent else "no address" \
                    if channel == mc.EMAIL else "no number"
                out.append({"id": p.id, "name": p.name, "class": p.department or "", "to": to,
                            "parent": p.parent_name or "", "why": why,
                            "told": f"{ABSENT}:{p.id}:{day:%Y-%m-%d}" in told})
            return out
        finally:
            s.close()

    def send_absent(self, person_ids: List[int], day: date) -> int:
        from app.models import Person
        s = self.db.get_session()
        try:
            when = datetime.combine(day, datetime.now().time())
            return sum(self._to_parent(ABSENT, s.get(Person, i), when) for i in person_ids)
        finally:
            s.close()

    def send_again(self, message_id: int) -> bool:
        """Somebody wants a failed message to be tried once more."""
        from app.models import Message
        s = self.db.get_session()
        try:
            m = s.get(Message, message_id)
            if m is None or m.status not in (FAILED, EXPIRED):
                return False
            m.status, m.error, m.tries = WAITING, "", 0
            m.created_at = m.next_try = datetime.now()
            s.commit()
        finally:
            s.close()
        self._wake.set()
        return True

    def test(self, channel: str, to: str, template: str = "", values=()) -> str:
        """Send one message now and wait for the answer: "" or what went wrong."""
        try:
            self._send(channel, mc.Outgoing(
                to, "Test message from ClassGuard. It works.", "ClassGuard: test", list(values),
                template))
            return ""
        except (mc.SendError, ValueError) as e:
            return str(e)

    # ---------------------------------------------------------------- sending
    @staticmethod
    def _send(channel: str, m: mc.Outgoing):
        a = account(channel)
        if channel in mc.PAID:
            m.to = mc.phone_number(m.to, str(settings()["country"]))
        mc.provider(channel, a).send(a, m)

    def start(self):
        super().start()
        self.bot.start()

    def stop(self, wait: float = 2.0):
        self.bot.stop()
        self._ending = True
        self._wake.set()
        if self.is_alive():
            self.join(wait)

    def run(self):
        while not self._ending:
            try:
                delay = self.step()
            except Exception:
                logger.exception("Sending messages failed")
                delay = 30.0
            if not self._ending:
                self._wake.wait(delay)
                self._wake.clear()

    def step(self, now: Optional[datetime] = None) -> float:
        """Send everything that is due. Returns the seconds until the next look."""
        from app.models import Message
        now = now or datetime.now()
        s = self.db.get_session()
        try:
            due = s.query(Message).filter(Message.status == WAITING, Message.next_try <= now) \
                .order_by(Message.id).limit(200).all()
            for m in due:
                if self._ending:
                    break
                if time.monotonic() < self._pause.get(m.channel, 0):
                    continue
                self._try(s, m, now)
                s.commit()
                self._on_change()
            waiting = s.query(Message.id).filter(Message.status == WAITING).first()
        finally:
            s.close()
        return 5.0 if waiting else 30.0

    def _try(self, s, m, now: datetime):
        if now - m.created_at > timedelta(minutes=LIFETIME_MIN.get(m.kind, 60)):
            m.status, m.error = EXPIRED, m.error or "Too old: there was no connection."
            return
        if m.channel in mc.PAID and self._sent_today(s, now) >= int(settings()["daily_limit"]):
            m.status, m.error = FAILED, "The daily limit for SMS and WhatsApp is reached."
            return
        try:
            self._send(m.channel, mc.Outgoing(m.recipient, m.text, m.subject or "",
                                              json.loads(m.values_json or "[]"),
                                              m.template or "", m.picture or ""))
        except (mc.SendError, ValueError) as e:
            m.error = str(e)[:300]
            if m.channel == mc.TELEGRAM and m.kind in (ARRIVAL, ABSENT) and "blocked" in m.error:
                forget_chat(s, m.recipient)            # they don't want it any more
            m.tries = (m.tries or 0) + 1
            if not getattr(e, "temporary", False) or m.tries > len(RETRY_S):
                m.status = FAILED
                return
            wait = getattr(e, "wait", None)
            if wait:                                   # the service asked everybody to wait
                self._pause[m.channel] = time.monotonic() + wait
                m.tries -= 1
            m.next_try = now + timedelta(seconds=wait or RETRY_S[m.tries - 1])
            return
        m.status, m.error, m.sent_at = SENT, "", datetime.now()

    @staticmethod
    def _sent_today(s, now: datetime) -> int:
        from app.models import Message
        return s.query(Message.id).filter(
            Message.channel.in_(mc.PAID), Message.status == SENT,
            Message.sent_at >= datetime.combine(now.date(), datetime.min.time())).count()
