"""For the build: checks that the version is the same everywhere and prints what is new.

    python packaging/release_notes.py version | notes"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def version() -> str:
    found = {
        "app/config.py": re.search(r'VERSION = "([\d.]+)"', read("app", "config.py")),
        "setup.py": re.search(r'version="([\d.]+)"', read("setup.py")),
        "packaging/installer.iss": re.search(r'AppVersion "([\d.]+)"',
                                             read("packaging", "installer.iss"))}
    numbers = {name: m and m.group(1) for name, m in found.items()}
    if len(set(numbers.values())) != 1 or None in numbers.values():
        raise SystemExit(f"The version numbers differ: {numbers}")
    return numbers["app/config.py"]


def notes(number: str) -> str:
    m = re.search(rf"^## {re.escape(number)}\n(.*?)(?=^## |\Z)", read("CHANGELOG.md"),
                  re.M | re.S)
    if not m or not m.group(1).strip():
        raise SystemExit(f"CHANGELOG.md says nothing about {number}.")
    return m.group(1).strip()


if __name__ == "__main__":
    print(version() if sys.argv[1:] == ["version"] else notes(version()))
