"""Which of the project's code --focus records line by line (SPEC.md §5b.10). Other project code
is recorded as calls without their lines. Not yet used by the recorder."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath


def module_name(path: str) -> str:
    """The module a file is, from its path relative to the project's root: app/orders.py is
    app.orders and pkg/__init__.py is pkg. The entry script goes by this name, not __main__."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if len(parts) > 1 and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


@dataclass(frozen=True)
class Spec:
    """One --focus value: all, none, a file (path.py), a file's code (path.py:Qual.name), or a
    module or its code (app.orders, app.orders.Order.*). Names may hold fnmatch globs."""

    file: str | None  # a path pattern, for the two forms naming a file
    name: str | None  # a dotted pattern: Qual.name after a file, else module(.qualname)

    @classmethod
    def parse(cls, text: str) -> Spec | None:
        """The spec text gives, or None for none. Raises ValueError if it can't be one."""
        text = text.strip()
        if text == "none":
            return None
        if text == "all":
            return cls(None, None)
        file, colon, name = text.replace("\\", "/").partition(":")
        if colon:
            if not file.endswith(".py") or not name or "/" in name:
                raise ValueError(f"{text!r}: give a file and a function, as in app/orders.py:f")
            return cls(file, name)
        if file.endswith(".py"):
            return cls(file, None)
        if not text or text.startswith(".") or text.endswith(".") or "/" in text:
            raise ValueError(f"{text!r}: give a module or function, as in app.orders.handle")
        return cls(None, text)

    def matches(self, path: str, module: str, qualname: str) -> bool:
        """Whether this spec focuses the code named qualname in the file at path. Code inside
        a function or class it focuses is focused too: closures, lambdas, nested classes and
        comprehensions."""
        if self.file is not None and not fnmatchcase(path, self.file):
            return False
        if self.name is None:
            return True
        if self.file is None and fnmatchcase(module, self.name):
            return True
        within = "" if self.file is not None else module + "."
        return any(fnmatchcase(within + name, self.name) for name in _enclosing(qualname))


def _enclosing(qualname: str) -> list[str]:
    """qualname and the qualnames of the code it sits in, without <locals>: for
    f.<locals>.g, f and f.g."""
    parts = [part for part in qualname.split(".") if part != "<locals>"]
    return [".".join(parts[:end]) for end in range(1, len(parts) + 1)]


class Focus:
    """A run's --focus values. With none given, all of the entry file is focused. Paths are
    relative to the project's root, with / between folders."""

    def __init__(self, entry: str, texts: list[str] | None = None) -> None:
        self.entry = entry
        self.given = bool(texts)
        specs = [Spec.parse(text) for text in texts or []]
        self.specs = [spec for spec in specs if spec is not None]

    def focused(self, path: str, qualname: str) -> bool:
        """Whether the code named qualname in the project file at path is recorded line by
        line."""
        if not self.given:
            return path == self.entry
        module = module_name(path)
        return any(spec.matches(path, module, qualname) for spec in self.specs)
