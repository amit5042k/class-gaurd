"""Letters for the parents: four on a page, each with the QR code that connects them with
the school's Telegram bot."""
from typing import Dict, List

from app.config import Config

WORDS = {
    "en": ("For the parents of", "Messages from the school on your phone, free of charge",
           ("Install the app “Telegram” (free).",
            "Point the phone's camera at the code and open the link.",
            "Press Start. That is all."),
           "You will be told when your child arrives or is absent. To end it, send /stop.",
           "This code is only for your family. Please don't pass it on."),
    "hi": ("के अभिभावकों के लिए", "स्कूल के संदेश आपके फ़ोन पर, बिना किसी शुल्क के",
           ("“Telegram” ऐप इंस्टॉल करें (मुफ़्त)।",
            "फ़ोन का कैमरा कोड पर रखें और लिंक खोलें।",
            "Start दबाएँ। बस इतना ही।"),
           "बच्चे के स्कूल पहुँचने या अनुपस्थित होने पर आपको सूचना मिलेगी। बंद करने के लिए /stop भेजें।",
           "यह कोड केवल आपके परिवार के लिए है। कृपया किसी और को न दें।"),
    "pa": ("ਦੇ ਮਾਪਿਆਂ ਲਈ", "ਸਕੂਲ ਦੇ ਸੁਨੇਹੇ ਤੁਹਾਡੇ ਫ਼ੋਨ 'ਤੇ, ਬਿਨਾਂ ਕਿਸੇ ਖਰਚੇ ਦੇ",
           ("“Telegram” ਐਪ ਇੰਸਟਾਲ ਕਰੋ (ਮੁਫ਼ਤ)।",
            "ਫ਼ੋਨ ਦਾ ਕੈਮਰਾ ਕੋਡ 'ਤੇ ਰੱਖੋ ਅਤੇ ਲਿੰਕ ਖੋਲ੍ਹੋ।",
            "Start ਦਬਾਓ। ਬੱਸ ਇੰਨਾ ਹੀ।"),
           "ਬੱਚੇ ਦੇ ਸਕੂਲ ਪਹੁੰਚਣ ਜਾਂ ਗੈਰਹਾਜ਼ਰ ਹੋਣ 'ਤੇ ਤੁਹਾਨੂੰ ਸੂਚਨਾ ਮਿਲੇਗੀ। ਬੰਦ ਕਰਨ ਲਈ /stop ਭੇਜੋ।",
           "ਇਹ ਕੋਡ ਸਿਰਫ਼ ਤੁਹਾਡੇ ਪਰਿਵਾਰ ਲਈ ਹੈ। ਕਿਰਪਾ ਕਰਕੇ ਕਿਸੇ ਹੋਰ ਨੂੰ ਨਾ ਦਿਓ।"),
}


def write_letters(path: str, students: List[Dict], language: str = "en") -> str:
    """students: [{"name", "class", "link"}]. Writes a PDF, four letters on each A4 page."""
    import qrcode
    from PyQt6.QtCore import QMarginsF, QRectF, Qt
    from PyQt6.QtGui import QColor, QFont, QPageLayout, QPageSize, QPainter, QPdfWriter, QPen
    if not students:
        raise ValueError("There is nobody to write to.")
    before, title, steps, what, only = WORDS.get(language, WORDS["en"])
    pdf = QPdfWriter(path)
    pdf.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    pdf.setPageMargins(QMarginsF(0, 0, 0, 0), QPageLayout.Unit.Millimeter)
    pdf.setResolution(300)
    pdf.setTitle("Letters for parents")
    mm = 300 / 25.4
    p = QPainter()
    if not p.begin(pdf):
        raise OSError("The file can't be written. Is it open in another program?")
    wrap = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft

    def text(x, y, w, s, size, bold=False, color="#191b2c", most=60.0):
        """Draws and returns where the next line can begin."""
        f = QFont("Segoe UI", 1)
        f.setPointSizeF(size)
        f.setBold(bold)
        p.setFont(f)
        p.setPen(QColor(color))
        box = p.boundingRect(QRectF(x, y, w, most * mm), wrap, s)
        p.drawText(QRectF(x, y, w, box.height() + mm), wrap, s)
        return y + box.height()
    try:
        for n, s in enumerate(students):
            if n and n % 4 == 0:
                pdf.newPage()
            if n % 4 == 0:                               # where to cut
                p.setPen(QPen(QColor("#9aa0b4"), 0.2 * mm, Qt.PenStyle.DashLine))
                p.drawLine(int(105 * mm), 0, int(105 * mm), int(297 * mm))
                p.drawLine(0, int(148.5 * mm), int(210 * mm), int(148.5 * mm))
            x, y = (9 + 105 * (n % 2)) * mm, (9 + 148.5 * (n // 2 % 2)) * mm
            w = 87 * mm
            y = text(x, y, w, Config.SCHOOL_NAME or "School", 13, True) + 1.5 * mm
            who = f"{s['name']}{', ' + s['class'] if s.get('class') else ''}"
            y = text(x, y, w, f"{before} {who}" if language == "en" or language not in WORDS
                     else f"{who} {before}", 10.5, True, "#d92f50") + 1.5 * mm
            y = text(x, y, w, title, 10) + 2.5 * mm
            code = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
            code.add_data(s["link"])
            code.make(fit=True)
            cells = code.get_matrix()
            side = 46 * mm / len(cells)
            left = x + (w - 46 * mm) / 2
            for r, row in enumerate(cells):
                for c, on in enumerate(row):
                    if on:
                        p.fillRect(QRectF(left + c * side, y + r * side, side + 1, side + 1),
                                   QColor("black"))
            y += 48 * mm
            for i, step in enumerate(steps, 1):
                y = text(x, y, w, f"{i}.  {step}", 10.5) + 0.8 * mm
            y = text(x, y + 1.2 * mm, w, what, 9.5, color="#565b73") + 0.8 * mm
            y = text(x, y, w, only, 9.5, color="#565b73") + 0.8 * mm
            text(x, y, w, s["link"], 6.5, color="#565b73")
    finally:
        p.end()
    return path
