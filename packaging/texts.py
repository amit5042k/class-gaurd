"""Lists the texts a user can see, for the catalogues in app/lang/ (see app/core/language.py).

    python packaging/texts.py               counts per file
    python packaging/texts.py <file> ...    the texts of these files, one per line

A text with values is written with {} in their place: "Cameras: {}"."""
import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Calls whose strings are shown.
SHOWN = {"QLabel", "QPushButton", "QCheckBox", "QGroupBox", "QAction", "QTableWidgetItem", "QRadioButton",
         "setText", "setToolTip", "setPlaceholderText", "setWindowTitle", "setTitle", "addItem", "addItems",
         "addTab", "addRow", "addAction", "setHorizontalHeaderLabels", "setSuffix", "setPrefix",
         "setSpecialValueText", "setTabText", "setItemText", "information", "warning", "critical", "question",
         "getText", "getItem", "getInt", "getOpenFileName", "getSaveFileName", "getExistingDirectory",
         "showMessage", "clear_image", "button", "_button", "tool", "lbl", "_hint", "show", "failed",
         "setInformativeText", "setLabelText", "VideoCanvas", "MoodPanel", "raise_alert"}
# These raise or return texts that end up on the screen.
LOGIC = {"raise", "return"}


def text_of(node):
    """The text of a string expression with {} for values, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = text_of(node.left), text_of(node.right)
        return None if a is None and b is None else (a if a is not None else "{}") + \
            (b if b is not None else "{}")
    return None


def is_text(s: str) -> bool:
    letters = re.sub(r"\{\}|&\w+;|<[^>]*>", "", s)
    return bool(re.search(r"[A-Za-z]{2}", letters)) and not re.fullmatch(r"[a-z0-9_./*:#%-]+", s) \
        and not re.search(r"[{;]\s*[\w-]+\s*:|background:|color:#", s)


def strings(node, out):
    s = text_of(node)
    if s is not None:
        if is_text(s):
            out.append(s)
        return
    if isinstance(node, (ast.IfExp,)):
        strings(node.body, out)
        strings(node.orelse, out)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for e in node.elts:
            strings(e, out)
    elif isinstance(node, ast.BoolOp):
        for e in node.values:
            strings(e, out)
    elif isinstance(node, ast.Dict):
        for e in node.values:
            strings(e, out)


def texts(path: str):
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in SHOWN or name.endswith("Error"):
                for a in list(node.args) + [k.value for k in node.keywords]:
                    strings(a, out)
        elif isinstance(node, (ast.Assign, ast.For)):       # tables of texts
            strings(node.value if isinstance(node, ast.Assign) else node.iter, out)
        elif isinstance(node, ast.Return) and node.value is not None:
            strings(node.value, out)
    return list(dict.fromkeys(out))


def files(folder="app"):
    for base, _dirs, names in os.walk(os.path.join(ROOT, folder)):
        for n in sorted(names):
            if n.endswith(".py"):
                yield os.path.relpath(os.path.join(base, n), ROOT)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        for p in sys.argv[1:]:
            for t in texts(os.path.join(ROOT, p)):
                print(t.replace("\n", "\\n"))
    else:
        total = set()
        for p in files():
            t = texts(os.path.join(ROOT, p))
            total |= set(t)
            if t:
                print(f"{len(t):5d} {sum(len(x.split()) for x in t):6d} words  {p}")
        print(len(total), "texts,", sum(len(x.split()) for x in total), "words")
