"""Shows the texts of all windows in the chosen language (app/core/language.py).

Qt's own functions that set a text are replaced by ones that translate it first. When the
program asks a window for its text, it gets the English one back that it had set. So nothing
else in ClassGuard, and nothing in its database, has to know about languages.
Nothing is replaced while the language is English."""
from PyQt6.QtCore import QTranslator, Qt
from PyQt6.QtGui import QAction, QFontMetrics, QPainter
from PyQt6.QtWidgets import (
    QAbstractButton, QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGroupBox, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QRadioButton,
    QSpinBox, QStatusBar, QTableWidget, QTableWidgetItem, QTabWidget, QTreeWidgetItem, QWidget
)

from app.core import language
from app.core.language import tr

ENGLISH = Qt.ItemDataRole.UserRole + 900        # where an item keeps its English text
_kept = {}                                      # (class, name) -> Qt's own function
_before = {}                                    # the same as it stands in the class, or None
_translator = None


def install(code: str):
    """Call it before the first window is made."""
    language.set_language(code)
    if language.active() and not _kept:
        _replace_all()
    _qt_itself()


def remove():
    """Back to Qt's own functions (for tests)."""
    for (cls, name), raw in _before.items():
        delattr(cls, name) if raw is None else setattr(cls, name, raw)
    _kept.clear()
    _before.clear()
    language.set_language("en")
    _qt_itself()


def _qt_itself():
    """OK, Cancel, Yes and so on, which Qt has no Hindi or Punjabi for."""
    global _translator
    app = QApplication.instance()
    if app is None:
        return
    if _translator is not None:
        app.removeTranslator(_translator)
        _translator = None
    if language.active():
        class Own(QTranslator):
            def translate(self, context, text, _hint=None, _n=-1):
                # (The names of keys must stay: "Ctrl+Left".)
                other = tr(text) if text and context != "QShortcut" else ""
                return other if other != text else ""

            def isEmpty(self):
                return False
        _translator = Own(app)
        app.installTranslator(_translator)


def _replace(cls, name, make):
    own = getattr(cls, name)
    _kept[(cls, name)], _before[(cls, name)] = own, vars(cls).get(name)
    setattr(cls, name, make(own))


def _args(*places):
    """Translate the arguments at these places, if they are texts or lists of texts."""
    def make(own):
        def f(*args, **kwargs):
            args = list(args)
            for i in places:
                if i < len(args):
                    if isinstance(args[i], str):
                        args[i] = tr(args[i])
                    elif isinstance(args[i], (list, tuple)):
                        args[i] = [tr(a) if isinstance(a, str) else a for a in args[i]]
            return own(*args, **kwargs)
        return f
    return make


def _setter(prop):
    def make(own):
        def f(self, text, *rest):
            if isinstance(text, str):
                self.setProperty(prop, text)
                text = tr(text)
            return own(self, text, *rest)
        return f
    return make


def _getter(prop):
    def make(own):
        def f(self):
            shown, english = own(self), self.property(prop)
            return english if isinstance(english, str) and tr(english) == shown else shown
        return f
    return make


def _starts_with_text(own):
    """QLabel("text"), QPushButton(icon, "text") …"""
    def f(self, *args, **kwargs):
        own(self, *args, **kwargs)
        text = next((a for a in args if isinstance(a, str)), None)
        if text:
            self.setText(text) if hasattr(self, "setText") else self.setTitle(text)
    return f


def _replace_all():
    for cls in (QLabel, QPushButton, QCheckBox, QRadioButton, QGroupBox, QAction):
        _replace(cls, "__init__", _starts_with_text)
    for cls in (QLabel, QAbstractButton, QAction):
        _replace(cls, "setText", _setter("englishText"))
        _replace(cls, "text", _getter("englishText"))
    _replace(QGroupBox, "setTitle", _setter("englishTitle"))
    _replace(QGroupBox, "title", _getter("englishTitle"))
    _replace(QWidget, "setWindowTitle", _setter("englishWindow"))
    _replace(QWidget, "windowTitle", _getter("englishWindow"))
    _replace(QWidget, "setToolTip", _setter("englishTip"))
    _replace(QWidget, "toolTip", _getter("englishTip"))
    _replace(QLineEdit, "setPlaceholderText", _args(1))
    for cls in (QSpinBox, QDoubleSpinBox):
        for name in ("setSuffix", "setPrefix", "setSpecialValueText"):
            _replace(cls, name, _args(1))
    _replace(QTabWidget, "addTab", _args(1, 2, 3))
    _replace(QTabWidget, "setTabText", _args(2))
    _replace(QTableWidget, "setHorizontalHeaderLabels", _args(1))
    _replace(QTreeWidgetItem, "setText", _args(2))
    _replace(QMenu, "addAction", _args(1, 2))
    _replace(QMenu, "addMenu", _args(1, 2))
    _replace(QStatusBar, "showMessage", _args(1))
    _replace(QFormLayout, "addRow", _args(1))
    _replace(QPainter, "drawText", _args(*range(1, 9)))
    _replace(QFontMetrics, "elidedText", _args(1))
    _replace(QFontMetrics, "horizontalAdvance", _args(1))
    for name in ("information", "warning", "critical", "question", "about"):
        _replace(QMessageBox, name, _static(1, 2))
    for name in ("getText", "getItem", "getInt", "getMultiLineText"):
        _replace(QInputDialog, name, _static(1, 2))
    for name in ("getOpenFileName", "getSaveFileName", "getOpenFileNames",
                 "getExistingDirectory"):
        _replace(QFileDialog, name, _static(1))
    _items()
    _combos()


def _static(*places):
    def make(own):
        return staticmethod(_args(*places)(own))
    return make


def _items():
    def init(own):
        def f(self, *args):
            own(self, *args)
            if args and isinstance(args[0], str):
                self.setText(args[0])
        return f

    def set_text(own):
        def f(self, text):
            other = tr(text)
            if other != text:
                self.setData(ENGLISH, text)
            own(self, other)
        return f

    def text(own):
        def f(self):
            shown, english = own(self), self.data(ENGLISH)
            return english if isinstance(english, str) and tr(english) == shown else shown
        return f

    def tip(own):
        return lambda self, text: own(self, tr(text))
    _replace(QTableWidgetItem, "__init__", init)
    _replace(QTableWidgetItem, "setText", set_text)
    _replace(QTableWidgetItem, "text", text)
    _replace(QTableWidgetItem, "setToolTip", tip)


def _combos():
    def add(own):
        def f(self, *args):
            n = self.count()
            text = next((a for a in args if isinstance(a, str)), None)
            own(self, *[tr(a) if a is text else a for a in args])
            if text is not None and self.count() > n:
                self.setItemData(n, text, ENGLISH)
        return f

    def add_all(_own):
        def f(self, texts):
            for t in texts:
                self.addItem(t)
        return f

    def set_item(own):
        def f(self, i, text):
            own(self, i, tr(text))
            self.setItemData(i, text, ENGLISH)
        return f

    def item(own):
        def f(self, i):
            shown, english = own(self, i), self.itemData(i, ENGLISH)
            return english if isinstance(english, str) and tr(english) == shown else shown
        return f

    def current(own):
        def f(self):
            shown, i = own(self), self.currentIndex()
            return self.itemText(i) if i >= 0 and _kept[(QComboBox, "itemText")](
                self, i) == shown else shown
        return f

    def find(own):
        def f(self, text, *flags):
            for i in range(self.count()):
                if self.itemText(i) == text:
                    return i
            return own(self, tr(text), *flags)
        return f

    def set_current(own):
        def f(self, text):
            i = self.findText(text)
            self.setCurrentIndex(i) if i >= 0 else own(self, text)
        return f
    for name, make in (("addItem", add), ("addItems", add_all), ("setItemText", set_item),
                       ("itemText", item), ("currentText", current), ("findText", find),
                       ("setCurrentText", set_current)):
        _replace(QComboBox, name, make)
