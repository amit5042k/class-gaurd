"""Hindi and Punjabi: the catalogue is sound, windows show it, and the program still reads
its own English texts."""
import re

import pytest

from app.core import language


@pytest.fixture
def speak():
    from app.ui import translate
    yield translate.install
    translate.remove()


def test_catalogue():
    rows = language.read_catalogue()
    assert len(rows) > 700 and len({r[0] for r in rows}) == len(rows)
    for r in rows:
        assert len(r) == 3 and all(r), r
        values = r[0].count("{}")
        for other in r[1:]:
            holes = re.findall(r"\{(\d*)(?::t)?\}", other)
            assert len(holes) <= values and (all(holes) or len(holes) == values), r
            assert all(int(h) < values for h in holes if h), r
        letters = re.sub(r"\{.*?\}|<[^>]*>", "", r[1] + r[2])
        assert not re.search("[A-Za-z]{3}", r[0]) or re.search("[\u0900-\u0a7f]", letters), r


def test_texts_with_values(speak):
    speak("hi")
    tr = language.tr
    assert tr("Cameras: 12") == "कैमरे: 12" and tr("▶  Play") == "▶  चलाएँ" and tr("Name:") == "नाम:"
    assert tr("About 12 people together at Gate 1") == "Gate 1 पर लगभग 12 लोग इकट्ठा"
    assert tr("Sad expression detected at 5A") == "5A पर भाव: उदास"
    assert tr("Starts 09:00, late after 10 min · Weekly off: Sat, Sun").endswith("शनि, रवि")
    assert tr("3 of 20 people") == "20 में से 3 लोग"
    for same in ("Main gate", "192.168.1.5", "Auto (UDP, falls back to TCP)", "", "PB 10 AB 1234"):
        assert tr(same) == same
    speak("pa")
    assert tr("Cameras: 12") == "ਕੈਮਰੇ: 12"


def test_windows_show_it_and_the_program_reads_english(qtbot, speak):
    from PyQt6.QtWidgets import (QAbstractButton, QComboBox, QDialogButtonBox, QGroupBox, QLabel, QLineEdit,
                                 QPushButton, QTableWidget, QTableWidgetItem)
    speak("hi")
    from app.ui.translate import _kept
    b = QPushButton("Cancel")
    qtbot.addWidget(b)
    assert b.text() == "Cancel" and _kept[(QAbstractButton, "text")](b) == "रद्द करें"
    c = QComboBox()
    qtbot.addWidget(c)
    c.addItems(["All", "Unread", "Main gate"])
    c.addItem("High", "high")
    c.setCurrentText("Unread")
    assert c.currentIndex() == 1 and c.currentText() == "Unread" and c.findText("High") == 3
    assert _kept[(QComboBox, "currentText")](c) == "नए" and c.itemData(3) == "high"
    c.clear()
    assert c.count() == 0
    t = QTableWidget(1, 1)
    qtbot.addWidget(t)
    t.setItem(0, 0, QTableWidgetItem("Absent"))
    assert t.item(0, 0).text() == "Absent" and _kept[(QTableWidgetItem, "text")](t.item(0, 0)) == "अनुपस्थित"
    _kept[(QTableWidgetItem, "setText")](t.item(0, 0), "typed by hand")
    assert t.item(0, 0).text() == "typed by hand"
    for w, text in ((QLabel("Cameras: 3"), "Cameras: 3"), (QGroupBox("Alerts"), "Alerts")):
        qtbot.addWidget(w)
        assert (w.text() if isinstance(w, QLabel) else w.title()) == text
    e = QLineEdit("Cancel")
    qtbot.addWidget(e)
    assert e.text() == "Cancel"                                       # what people type is never touched
    box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    qtbot.addWidget(box)
    assert _kept[(QAbstractButton, "text")](box.buttons()[0]) == "रद्द करें"


def test_whole_program_in_punjabi(qtbot, db, speak):
    from app.core.camera_manager import CameraManager
    from app.ui.main_window import MainWindow
    from app.ui.pages.camera_management import CameraDialog
    speak("pa")
    from PyQt6.QtWidgets import QLabel

    from app.ui.translate import _kept
    m = CameraManager(db)
    m.add_camera({"name": "Gate", "brand": "Dahua", "host": "127.0.0.1", "port": 1, "camera_type": "IP Camera"})
    w = MainWindow(db)
    qtbot.addWidget(w)
    try:
        w.show()
        for key in w._pages:
            w._sidebar.set_active(key)
        d = CameraDialog(m.get_all_cameras()[0], w)
        qtbot.addWidget(d)
        data = d.get_data()
        assert data["brand"] == "Dahua" and data["camera_type"] == "IP Camera"        # stored in English
        shown = [_kept[(QLabel, "text")](x) for x in w.findChildren(QLabel)]
        assert any("ਕੈਮਰੇ" in x for x in shown)
    finally:
        w.close()


def test_english_changes_nothing(qtbot, speak):
    from PyQt6.QtWidgets import QLabel
    before = QLabel.setText
    speak("en")
    assert QLabel.setText == before and language.tr("Cancel") == "Cancel"
