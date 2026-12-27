"""Keep the translations in step with the app.

    python scripts/words.py        what is missing or left over, in every language
    python scripts/words.py es     bring static/words-es.json up to date

The second one adds every text that isn't translated yet with "" next to it, takes out what the app
no longer says, and keeps the rest. For a new language it makes the file. Then fill in the "".

Leave {names in braces} and <tags> as they are. "fixes" is for small words that change with what is
filled in: in Spanish, "a las 1:" becomes "a la 1:".
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "backend" / "clearpath"

_IN_BRACKETS = re.compile(r"\[\[(.+?)\]\]", re.DOTALL)
_IN_SCRIPT = re.compile(r"""\bt\(\s*("(?:[^"\\\n]|\\.)*")""")


def _tidy(text: str) -> str:
    return " ".join(text.split())


def _in_python(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            first = node.args[0]
            if node.func.id in ("t", "later") and isinstance(first, ast.Constant):
                found.append(first.value)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and path.name not in ("i18n.py", "pages.py"):
            found += map(_tidy, _IN_BRACKETS.findall(node.value))
        elif isinstance(node, ast.Assign) and path.name == "pages.py" and isinstance(node.value, ast.Constant):
            found += map(_tidy, _IN_BRACKETS.findall(str(node.value.value)))
        elif isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "THINGS":
            found += [key.value for key in node.value.keys]
    return found


def used() -> list[str]:
    """Every text the app can show, in the order of the files."""
    found = []
    for path in sorted(APP.glob("templates/*.html")):
        found += map(_tidy, _IN_BRACKETS.findall(path.read_text(encoding="utf-8")))
    for path in sorted(APP.glob("static/*.js")):
        found += [json.loads(text) for text in _IN_SCRIPT.findall(path.read_text(encoding="utf-8"))]
    for path in sorted(APP.glob("*.py")):
        found += _in_python(path)
    return list(dict.fromkeys(found))


def file_of(language: str) -> Path:
    return APP / "static" / f"words-{language}.json"


def read(language: str) -> dict:
    path = file_of(language)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"fixes": {}, "words": {}}


def update(language: str) -> None:
    file = read(language)
    file["words"] = {text: file["words"].get(text, "") for text in used()}
    file_of(language).write_text(json.dumps(file, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main() -> None:
    if len(sys.argv) > 1:
        update(sys.argv[1])
    texts = used()
    for path in sorted(APP.glob("static/words-*.json")):
        language = path.stem.removeprefix("words-")
        words = read(language)["words"]
        missing = [text for text in texts if not words.get(text)]
        left = [text for text in words if text not in texts]
        print(f"{language}: {len(texts) - len(missing)} of {len(texts)} translated, {len(left)} left over")
        for text in missing:
            print(f"  missing: {text}")
        for text in left:
            print(f"  left over: {text}")


if __name__ == "__main__":
    main()
