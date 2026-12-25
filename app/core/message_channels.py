"""The ways a message can leave the school: Telegram, e-mail, SMS, WhatsApp.

Each needs an account that the school sets up. Everything here only sends; when and
to whom is decided in messenger.py."""
import logging
import os
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

TIMEOUT = 15
TELEGRAM, EMAIL, SMS, WHATSAPP = "telegram", "email", "sms", "whatsapp"
URLS = {"telegram": "https://api.telegram.org", "msg91": "https://control.msg91.com/api/v5/flow",
        "fast2sms": "https://www.fast2sms.com/dev/bulkV2",
        "twilio": "https://api.twilio.com/2010-04-01/Accounts",
        "whatsapp": "https://graph.facebook.com"}


class SendError(Exception):
    """temporary: worth another try later. wait: seconds the service asked for."""

    def __init__(self, text: str, temporary: bool = False, wait: Optional[float] = None):
        super().__init__(text)
        self.temporary, self.wait = temporary or wait is not None, wait


@dataclass
class Outgoing:
    to: str
    text: str
    subject: str = ""
    values: List[str] = field(default_factory=list)     # for approved templates, in order
    template: str = ""                                   # its number or name at the provider
    picture: str = ""


def phone_number(text: str, country: str = "91") -> str:
    """98000 00001 -> 919800000001. Raises ValueError if it can't be a number."""
    text = (text or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+") or text.startswith("00"):
        digits = digits.lstrip("0")
    else:
        digits = digits.lstrip("0")
        if len(digits) <= 10:
            digits = country + digits
    if not 10 <= len(digits) <= 15:
        raise ValueError(f"“{text}” is not a complete phone number.")
    return digits


def _post(url: str, **kw) -> requests.Response:
    try:
        r = requests.post(url, timeout=TIMEOUT, headers={
            "User-Agent": "ClassGuard", **kw.pop("headers", {})}, **kw)
    except requests.exceptions.SSLError:
        raise SendError("The connection is not secure (certificate problem). Check the date and "
                        "time of this PC.") from None
    except requests.RequestException:
        raise SendError("No connection to the internet or to the service.", True) from None
    if r.status_code == 429:
        try:
            wait = float(r.json()["parameters"]["retry_after"])
        except (ValueError, KeyError, TypeError):
            wait = float(r.headers.get("Retry-After") or 60)
        raise SendError("Too many messages at once.", True, min(wait, 3600))
    if r.status_code >= 500:
        raise SendError(f"The service has a problem ({r.status_code}).", True)
    return r


def _json(r: requests.Response) -> dict:
    try:
        d = r.json()
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


# ----------------------------------------------------------------- telegram
def send_telegram(s: Dict, m: Outgoing):
    base = f"{URLS['telegram']}/bot{s.get('token', '')}"
    if m.picture and os.path.exists(m.picture):
        with open(m.picture, "rb") as f:
            r = _post(f"{base}/sendPhoto", data={"chat_id": m.to, "caption": m.text[:1000]},
                      files={"photo": ("photo.jpg", f, "image/jpeg")})
    else:
        r = _post(f"{base}/sendMessage", data={"chat_id": m.to, "text": m.text[:4000]})
    d = _json(r)
    if not d.get("ok"):
        raise SendError(_telegram_problem(r.status_code, str(d.get("description", ""))))


def _telegram_problem(code: int, text: str) -> str:
    if code in (401, 404):
        return "Telegram does not know this bot. Please check the token."
    if "chat not found" in text or "bot can't initiate" in text:
        return "This person has not written to the bot yet. They must open it and press Start."
    if "blocked" in text or "kicked" in text:
        return "This person has blocked the bot."
    return f"Telegram: {text or code}"


def telegram_chats(token: str) -> List[Tuple[str, str]]:
    """(chat number, name) of everybody who wrote to the bot in the last 24 hours."""
    r = _post(f"{URLS['telegram']}/bot{token}/getUpdates")
    d = _json(r)
    if not d.get("ok"):
        raise SendError(_telegram_problem(r.status_code, str(d.get("description", ""))))
    out = {}
    for u in d.get("result") or []:
        chat = next((u[k]["chat"] for k in ("message", "my_chat_member", "channel_post")
                     if isinstance(u.get(k), dict) and isinstance(u[k].get("chat"), dict)), None)
        if chat and "id" in chat:
            name = chat.get("title") or " ".join(
                str(chat[k]) for k in ("first_name", "last_name") if chat.get(k))
            out[str(chat["id"])] = name or str(chat["id"])
    return list(out.items())


# ------------------------------------------------------------------- e-mail
def send_email(s: Dict, m: Outgoing):
    if "@" not in m.to:
        raise SendError(f"“{m.to}” is not an e-mail address.")
    msg = EmailMessage()
    msg["From"] = s.get("sender") or s.get("user", "")
    msg["To"] = m.to
    msg["Subject"] = (m.subject or m.text.splitlines()[0])[:120].replace("\n", " ")
    msg.set_content(m.text)
    if m.picture and os.path.exists(m.picture):
        with open(m.picture, "rb") as f:
            msg.add_attachment(f.read(), maintype="image", subtype="jpeg", filename="photo.jpg")
    host, port = s.get("host", ""), int(s.get("port") or 587)
    context = ssl.create_default_context()
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT)
        with server:
            if port != 465:
                server.starttls(context=context)
            server.login(s.get("user", ""), s.get("password", ""))
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise SendError("The mail server refused the login. Gmail and Outlook need an “app "
                        "password”, not the normal one.") from None
    except smtplib.SMTPRecipientsRefused:
        raise SendError(f"The mail server refused the address {m.to}.") from None
    except (smtplib.SMTPNotSupportedError, ssl.SSLError):
        raise SendError("The mail server does not offer a secure connection on this port.") \
            from None
    except smtplib.SMTPResponseException as e:
        raise SendError(f"Mail server: {e.smtp_code} "
                        f"{bytes(e.smtp_error).decode(errors='replace')[:150]}",
                        400 <= e.smtp_code < 500) from None
    except (OSError, smtplib.SMTPException):
        raise SendError(f"The mail server {host} can't be reached.", True) from None


# ---------------------------------------------------------------------- SMS
def _msg91(s: Dict, m: Outgoing):
    if not m.template:
        raise SendError("MSG91 needs the template ID of this message (Messages, Parents).")
    person = {"mobiles": m.to, **{f"var{i}": v for i, v in enumerate(m.values, 1)}}
    r = _post(URLS["msg91"], headers={"authkey": s.get("key", "")},
              json={"template_id": m.template, "short_url": "0", "recipients": [person]})
    d = _json(r)
    if r.status_code != 200 or str(d.get("type", "")).lower() != "success":
        raise SendError(f"MSG91: {d.get('message') or r.status_code}")


def _fast2sms(s: Dict, m: Outgoing):
    if not m.template:
        raise SendError("Fast2SMS needs the message ID of the approved template (Messages, "
                        "Parents).")
    r = _post(URLS["fast2sms"], headers={"authorization": s.get("key", "")}, json={
        "route": "dlt", "sender_id": s.get("sender", ""), "message": m.template,
        "variables_values": "|".join(v.replace("|", " ") for v in m.values),
        "numbers": m.to[-10:], "flash": "0"})
    d = _json(r)
    if d.get("return") is not True:
        text = d.get("message")
        raise SendError(f"Fast2SMS: {text if isinstance(text, str) else text or r.status_code}")


def _twilio(s: Dict, m: Outgoing):
    r = _post(f"{URLS['twilio']}/{s.get('user', '')}/Messages.json",
              auth=(s.get("user", ""), s.get("key", "")),
              data={"To": f"+{m.to}", "From": s.get("sender", ""), "Body": m.text[:1500]})
    if r.status_code not in (200, 201):
        raise SendError(f"Twilio: {_json(r).get('message') or r.status_code}")


def _web(s: Dict, m: Outgoing):
    """Any other provider: its web address with {phone}, {text} and {template} in it."""
    from urllib.parse import quote
    url = s.get("url", "")
    if not url.lower().startswith("https://"):
        raise SendError("The web address of the provider must start with https://")
    fill = {"phone": m.to, "text": m.text, "template": m.template, "key": s.get("key", ""),
            "sender": s.get("sender", "")}
    for k, v in fill.items():
        url = url.replace("{" + k + "}", quote(v, safe=""))
    try:
        r = requests.get(url, timeout=TIMEOUT, headers={"User-Agent": "ClassGuard"})
    except requests.RequestException:
        raise SendError("No connection to the internet or to the provider.", True) from None
    if not r.ok:
        raise SendError(f"The provider answered {r.status_code}: {r.text[:120]}",
                        r.status_code >= 500)


def _whatsapp(s: Dict, m: Outgoing):
    """Meta's Cloud API. Messages the school starts must use an approved template."""
    if not m.template:
        raise SendError("WhatsApp needs the name of an approved template (Messages, Parents).")
    name, _, language = m.template.partition("/")
    body = {"messaging_product": "whatsapp", "to": m.to, "type": "template",
            "template": {"name": name.strip(), "language": {"code": language.strip() or "en"}}}
    if m.values:
        body["template"]["components"] = [{"type": "body", "parameters": [
            {"type": "text", "text": v or "-"} for v in m.values]}]
    r = _post(f"{URLS['whatsapp']}/{s.get('version') or 'v24.0'}/{s.get('user', '')}/messages",
              headers={"Authorization": f"Bearer {s.get('key', '')}"}, json=body)
    error = _json(r).get("error")
    if not r.ok or error:
        text = error.get("message") if isinstance(error, dict) else r.status_code
        raise SendError(f"WhatsApp: {text}")


class Field(NamedTuple):
    key: str
    label: str
    secret: bool = False
    hint: str = ""


class Provider(NamedTuple):
    label: str
    fields: Tuple[Field, ...]
    send: Callable[[Dict, Outgoing], None]


_KEY = Field("key", "API key:", True)
PROVIDERS: Dict[str, Dict[str, Provider]] = {
    TELEGRAM: {"telegram": Provider("Telegram bot", (
        Field("token", "Bot token:", True, "In Telegram, write to @BotFather: /newbot"),),
        send_telegram)},
    EMAIL: {"smtp": Provider("Mail server", (
        Field("host", "Mail server:", hint="smtp.gmail.com"), Field("port", "Port:", hint="587"),
        Field("user", "User name:", hint="name@school.example"),
        Field("password", "Password:", True, "Gmail: an app password"),
        Field("sender", "Sender:", hint="empty = user name")), send_email)},
    SMS: {
        "msg91": Provider("MSG91", (_KEY,), _msg91),
        "fast2sms": Provider("Fast2SMS", (_KEY, Field("sender", "Sender ID:", hint="6 letters")),
                             _fast2sms),
        "twilio": Provider("Twilio", (Field("user", "Account SID:"),
                                      Field("key", "Auth token:", True),
                                      Field("sender", "From number:", hint="+91…")), _twilio),
        "web": Provider("Other provider (web address)", (
            Field("url", "Web address:", hint="https://…?to={phone}&text={text}&key={key}"),
            Field("key", "{key}:", True), Field("sender", "{sender}:")), _web)},
    WHATSAPP: {"meta": Provider("WhatsApp Cloud API (Meta)", (
        Field("user", "Phone number ID:"), Field("key", "Access token:", True),
        Field("version", "API version:", hint="v24.0")), _whatsapp)},
}
LABELS = {TELEGRAM: "Telegram", EMAIL: "E-mail", SMS: "SMS", WHATSAPP: "WhatsApp"}
PAID = (SMS, WHATSAPP)


def provider(channel: str, account: Dict) -> Provider:
    choices = PROVIDERS[channel]
    return choices.get(account.get("provider", ""), next(iter(choices.values())))


def is_set_up(channel: str, account: Dict) -> bool:
    """Filled in completely enough to try."""
    optional = {"sender", "version", "port"} if channel != SMS else {"sender"}
    return all(account.get(f.key) for f in provider(channel, account).fields
               if f.key not in optional)
