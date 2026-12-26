"""Connects parents with the school's Telegram bot, and answers them.

A bot may only write to people who have opened it. So every student has a secret code;
the letter for the parents shows it as a QR code (https://t.me/<bot>?start=<code>). Whoever
opens it and presses Start is connected with this student, which is their consent, and
gets the messages until they send /stop or block the bot."""
import json
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import requests

from app.config import Config
from app.core import message_channels as mc

logger = logging.getLogger(__name__)

LISTEN_S = 20                      # one question for news stays open so long
MOST = 4                           # people per student: parents, grandparents
PAUSE_S = (5, 15, 60, 300)
OFF, RUNNING, TROUBLE = "off", "running", "trouble"
LANGUAGES = ("en", "hi", "pa")
ANSWERS = {
    "welcome": {
        "en": "Connected. {school} will write to you here about {name} ({class}): arrival and "
              "absence. To end this, send /stop",
        "hi": "जुड़ गया। {school} आपको यहाँ {name} ({class}) के आने और अनुपस्थित होने की सूचना देगा। "
              "बंद करने के लिए /stop भेजें।",
        "pa": "ਜੁੜ ਗਿਆ। {school} ਤੁਹਾਨੂੰ ਇੱਥੇ {name} ({class}) ਦੇ ਆਉਣ ਅਤੇ ਗੈਰਹਾਜ਼ਰ ਹੋਣ ਦੀ ਸੂਚਨਾ "
              "ਦੇਵੇਗਾ। ਬੰਦ ਕਰਨ ਲਈ /stop ਭੇਜੋ।"},
    "stopped": {
        "en": "You will get no more messages. To start again, scan the code of the school once more.",
        "hi": "अब आपको कोई संदेश नहीं मिलेगा। फिर शुरू करने के लिए स्कूल का कोड दोबारा स्कैन करें।",
        "pa": "ਹੁਣ ਤੁਹਾਨੂੰ ਕੋਈ ਸੁਨੇਹਾ ਨਹੀਂ ਮਿਲੇਗਾ। ਦੁਬਾਰਾ ਸ਼ੁਰੂ ਕਰਨ ਲਈ ਸਕੂਲ ਦਾ ਕੋਡ ਫਿਰ ਸਕੈਨ ਕਰੋ।"},
    "wrong": {
        "en": "This code is not valid any more. Please ask the school office for a new letter.",
        "hi": "यह कोड अब मान्य नहीं है। कृपया स्कूल कार्यालय से नया पत्र लें।",
        "pa": "ਇਹ ਕੋਡ ਹੁਣ ਠੀਕ ਨਹੀਂ ਹੈ। ਕਿਰਪਾ ਕਰਕੇ ਸਕੂਲ ਦਫ਼ਤਰ ਤੋਂ ਨਵੀਂ ਚਿੱਠੀ ਲਓ।"},
    "full": {
        "en": "Enough people are connected for this student already. Please ask the school office.",
        "hi": "इस छात्र के लिए पहले से पर्याप्त लोग जुड़े हैं। कृपया स्कूल कार्यालय से पूछें।",
        "pa": "ਇਸ ਵਿਦਿਆਰਥੀ ਲਈ ਪਹਿਲਾਂ ਹੀ ਕਾਫ਼ੀ ਲੋਕ ਜੁੜੇ ਹਨ। ਕਿਰਪਾ ਕਰਕੇ ਸਕੂਲ ਦਫ਼ਤਰ ਤੋਂ ਪੁੱਛੋ।"},
    "other": {
        "en": "This is an automatic service of {school}. Nobody reads messages here: please call the "
              "school. Parents connect with the code on the school's letter.",
        "hi": "यह {school} की अपने आप चलने वाली सेवा है। यहाँ संदेश कोई नहीं पढ़ता: कृपया स्कूल को फ़ोन "
              "करें। अभिभावक स्कूल के पत्र पर दिए कोड से जुड़ते हैं।",
        "pa": "ਇਹ {school} ਦੀ ਆਪਣੇ ਆਪ ਚੱਲਣ ਵਾਲੀ ਸੇਵਾ ਹੈ। ਇੱਥੇ ਸੁਨੇਹੇ ਕੋਈ ਨਹੀਂ ਪੜ੍ਹਦਾ: ਕਿਰਪਾ ਕਰਕੇ "
              "ਸਕੂਲ ਨੂੰ ਫ਼ੋਨ ਕਰੋ। ਮਾਪੇ ਸਕੂਲ ਦੀ ਚਿੱਠੀ 'ਤੇ ਦਿੱਤੇ ਕੋਡ ਨਾਲ ਜੁੜਦੇ ਹਨ।"},
}


# ------------------------------------------------------------- who is connected
def chats_of(person) -> List[Dict]:
    """[{"id", "name", "since"}] of the people connected with this student."""
    try:
        found = json.loads(person.telegram_chats or "[]")
        return [c for c in found if isinstance(c, dict) and c.get("id")]
    except ValueError:
        return []


def _set_chats(person, chats: List[Dict]):
    person.telegram_chats = json.dumps(chats, ensure_ascii=False) if chats else None


def code_of(person) -> str:
    """The student's secret code; made when it is needed for the first time (commit!)."""
    if not person.telegram_code:
        person.telegram_code = secrets.token_urlsafe(12)
    return person.telegram_code


def new_code(person):
    """The old letter is not valid any more, and nobody is connected."""
    person.telegram_code = secrets.token_urlsafe(12)
    _set_chats(person, [])


def forget_chat(session, chat: str) -> int:
    """This person gets nothing any more. Returns from how many students they were taken."""
    from app.models import Person
    n = 0
    for p in session.query(Person).filter(Person.telegram_chats.isnot(None)):
        chats = chats_of(p)
        left = [c for c in chats if str(c["id"]) != str(chat)]
        if len(left) != len(chats):
            _set_chats(p, left)
            if not left:
                p.notify_parent = False
            n += 1
    session.commit()
    return n


def link(username: str, code: str) -> str:
    return f"https://t.me/{username}?start={code}"


# ------------------------------------------------------------------------- bot
class TelegramBot(threading.Thread):
    """Listens to what is written to the bot. Runs only while parents get their messages by
    Telegram, because a bot can be listened to from one place only."""

    def __init__(self, db, account, wanted, language=lambda: "en"):
        """account() -> {"token"}; wanted() -> bool; language() -> "en", "hi", "pa"."""
        super().__init__(name="telegram bot", daemon=True)
        self.db, self._account, self._wanted, self._language = db, account, wanted, language
        self.state, self.text, self.username = OFF, "", ""
        self._token, self._offset, self._failures = "", None, 0
        self._recent: Dict[str, Tuple[str, datetime]] = {}
        self._ending = threading.Event()
        self._wake = threading.Event()

    def stop(self):
        """Returns at once; an open question to Telegram ends with the program."""
        self._ending.set()
        self._wake.set()

    def look(self):
        """The settings were changed."""
        self._failures = 0
        self._wake.set()

    def recent(self) -> List[Tuple[str, str]]:
        """(chat number, name) of who wrote in the last 24 hours, the newest first."""
        since = datetime.now() - timedelta(hours=24)
        return [(c, n) for c, (n, when) in sorted(self._recent.items(), key=lambda i: i[1][1],
                                                  reverse=True) if when > since]

    def run(self):
        while not self._ending.is_set():
            try:
                pause = self.step()
            except mc.SendError as e:
                pause = self._trouble(str(e))
            except Exception:
                logger.exception("Listening to Telegram failed")
                pause = self._trouble("Unexpected error, see the log file.")
            if pause:
                self._wake.wait(pause)
                self._wake.clear()

    def _trouble(self, text: str) -> float:
        self.state, self.text = TROUBLE, text
        self._failures += 1
        return PAUSE_S[min(self._failures, len(PAUSE_S)) - 1]

    def step(self) -> float:
        """Ask for news once and answer. Returns the seconds until the next time."""
        token = self._account().get("token", "") if self._wanted() else ""
        if not token:
            self.state, self.text = OFF, ""
            return 5.0
        if token != self._token:
            self._offset, self.username = None, ""
            self.username = str(self._ask(token, "getMe").get("username") or "")
            self._token = token
        args = {"timeout": LISTEN_S, "allowed_updates": json.dumps(["message", "my_chat_member"])}
        if self._offset is not None:
            args["offset"] = self._offset
        news = self._ask(token, "getUpdates", args)
        self.state, self.text, self._failures = RUNNING, "", 0
        for update in news if isinstance(news, list) else []:
            if self._ending.is_set():
                break                         # Telegram keeps it for the next start
            try:
                self._handle(token, update)
            except mc.SendError as e:
                logger.info("Telegram answer not sent: %s", e)
            self._offset = int(update.get("update_id", 0)) + 1
        return 0.0

    def _ask(self, token: str, method: str, data: dict = None):
        """The "result" of an answer; raises SendError without the token in its text."""
        try:
            r = requests.post(f"{mc.URLS['telegram']}/bot{token}/{method}", data=data or {},
                              timeout=(10, LISTEN_S + 15), headers={"User-Agent": "ClassGuard"})
            d = r.json()
        except (requests.RequestException, ValueError):
            raise mc.SendError("No connection to Telegram.", True) from None
        if d.get("ok"):
            return d.get("result")
        text = str(d.get("description", ""))
        if r.status_code == 409:
            raise mc.SendError("Another PC or program listens to the same bot. Make a bot of its "
                               "own for this ClassGuard with @BotFather.")
        if r.status_code == 429:
            time.sleep(min(30, float((d.get("parameters") or {}).get("retry_after") or 5)))
        raise mc.SendError(mc.telegram_problem(r.status_code, text))

    # --------------------------------------------------------------- messages
    def _handle(self, token: str, update: dict):
        m = update.get("message") or update.get("my_chat_member")
        chat = m.get("chat") if isinstance(m, dict) else None
        if not isinstance(chat, dict) or "id" not in chat:
            return
        number = str(chat["id"])
        name = " ".join(str(chat[k]) for k in ("first_name", "last_name") if chat.get(k)) or \
            str(chat.get("title") or number)
        if "my_chat_member" in update:
            if (m.get("new_chat_member") or {}).get("status") in ("kicked", "left"):
                self._forget(number)
                self._recent.pop(number, None)
            return
        self._recent[number] = (name[:80], datetime.now())
        if chat.get("type", "private") != "private":
            return                                      # groups: no answers, no children's names
        words = str(m.get("text") or "").split()
        command = words[0].split("@")[0].lower() if words else ""
        if command == "/start" and len(words) > 1:
            kind, values = self.connect(words[1], number, name)
        elif command == "/stop":
            self._forget(number)
            kind, values = "stopped", {}
        else:
            kind, values = "other", {}
        self._ask(token, "sendMessage", {"chat_id": number, "text": self.answer(kind, values)})

    def connect(self, code: str, chat: str, name: str) -> Tuple[str, Dict[str, str]]:
        """Somebody opened a student's letter: ("welcome" / "wrong" / "full", values)."""
        from app.models import Person
        s = self.db.get_session()
        try:
            p = s.query(Person).filter(Person.telegram_code == code,
                                       Person.is_active.is_(True)).first() if code else None
            if p is None:
                return "wrong", {}
            chats = chats_of(p)
            if chat not in [str(c["id"]) for c in chats]:
                if len(chats) >= MOST:
                    return "full", {}
                chats.append({"id": chat, "name": name[:80],
                              "since": datetime.now().strftime("%Y-%m-%d %H:%M")})
                _set_chats(p, chats)
            p.notify_parent = True                      # they opened it and pressed Start
            s.commit()
            return "welcome", {"name": p.name, "class": p.department or ""}
        finally:
            s.close()

    def _forget(self, chat: str):
        s = self.db.get_session()
        try:
            forget_chat(s, chat)
        finally:
            s.close()

    def answer(self, kind: str, values: Dict[str, str]) -> str:
        """In the language chosen for parents, and in English."""
        values = {"school": Config.SCHOOL_NAME or "the school", "name": "", "class": "", **values}

        def one(language: str) -> str:
            text = ANSWERS[kind][language]
            for k, v in values.items():
                text = text.replace("{" + k + "}", v)
            return text.replace(" ()", "")
        chosen: Optional[str] = self._language()
        return one("en") if chosen not in ("hi", "pa") else f"{one(chosen)}\n\n{one('en')}"
