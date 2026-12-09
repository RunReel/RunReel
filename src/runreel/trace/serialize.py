"""Turn live Python values into trace values.

Numbers, strings, booleans and None stay inline. Anything else becomes a heap object, referred
to as {"ref": id}, with an id that is stable for the whole run and never reused. Unchanged
containers come back as the very object sent last time, so the encoder can skip them by
identity instead of comparing them item by item.

heap() runs at every step for every object the program can reach, so most of a recording's
time goes there. Whether an object changed is checked in place, without copying it, and a step
where nothing in the heap changed gets back the previous step's heap.

Reading or describing a value never runs the program's own code, so recording can't change
what the program does:
- A container whose class redefines how it's read (its __len__, __iter__, keys or values) is
  read through the built-in type's methods, and fields come straight from where they are
  stored, without properties or a custom __getattribute__ running.
- A class is read through type's own descriptors, for its name, its bases and what it
  defines, so a metaclass's __getattribute__, __getattr__, __eq__ or __hash__ never runs.
- printed() writes an object's printed form itself, calling repr() only for built-in types
  whose repr reads nothing but their own data, and described() gives an exception's message
  only when a built-in __str__ prints it from plain values.

Reels get shared, so os.environ and os.environb are shown by name only, wherever they turn up:
the environment holds keys and tokens, and a program that merely keeps os.environ in a variable
would otherwise put every one of them in its reel.
"""

from __future__ import annotations

import math
import os
import re
import types
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from operator import is_
from typing import Any, Literal, cast

from runreel.trace.model import HeapObject, Value

MAX_ITEMS = 200  # items shown per collection; the rest are counted in "more"
MAX_OBJECTS = 1000  # objects shown per step; any further ones become placeholders
MAX_STR = 1000  # characters kept of a string
MAX_REPR = 200  # characters kept of an object's printed form
LABEL_STR = 60  # format 2: characters kept of a string in a table
LABEL_PRINTED = 40  # and of the printed form a label carries
SAFE_INT = 2**53 - 1  # larger integers lose precision in JavaScript, so they are tagged
# Memory addresses in printed forms, as in "<function f at 0x7f3a2c1b>". They change on every
# run, so keeping them would make two recordings of the same program differ. Only an address
# that ends a <...> form counts, so text such as b"jump at 0x1f" is left alone.
_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+(?=>)")


def without_addresses(text: str) -> str:
    """text with the memory addresses taken out of the printed forms in it."""
    return _ADDRESS.sub("", text)


_INF: Value = {"inf": 1}
_NEG_INF: Value = {"inf": -1}
_NAN: Value = {"nan": 1}
_SEQS = (list, tuple, set, frozenset, deque)
_CONTAINERS = (*_SEQS, dict)
_READERS = ("__len__", "__iter__", "keys", "values")  # what reading a container calls
_OPAQUE = (
    type,
    types.ModuleType,
    types.FunctionType,
    types.BuiltinFunctionType,
    types.MethodType,
    types.CodeType,
    types.FrameType,
    types.GeneratorType,
)
_ENVIRON = os._Environ  # the class of os.environ and os.environb
# type's own descriptors, read instead of looking an attribute up on a class, which goes
# through its metaclass, and a metaclass can redefine that.
_MRO: Any = type.__dict__["__mro__"]
_OWN: Any = type.__dict__["__dict__"]
_NAME: Any = type.__dict__["__name__"]
_QUALNAME: Any = type.__dict__["__qualname__"]
_MODULE: Any = type.__dict__["__module__"]
_FLAGS: Any = type.__dict__["__flags__"]
_HEAP_TYPE = 1 << 9  # in __flags__: the class was made at run time, as a class statement does
# The same for the objects that printed() and described() read.
_ARGS: Any = BaseException.__dict__["args"]
_OS_PARTS: tuple[Any, ...] = tuple(
    OSError.__dict__[name] for name in ("errno", "strerror", "filename", "filename2")
)
_FUNC: Any = types.MethodType.__dict__["__func__"]
_SELF: Any = types.MethodType.__dict__["__self__"]
_NAMESPACE: Any = vars(types.ModuleType)["__dict__"]
# Built-in types whose repr() reads nothing but the object's own data, so it can't run the
# program's code: printed() calls repr() for these alone. Types are looked up by id here and
# below, since putting a class in a set or a dict hashes it, and a metaclass can redefine that.
_REPRS = frozenset(
    map(
        id,
        (
            type(None),
            bool,
            int,
            float,
            complex,
            str,
            bytes,
            bytearray,
            range,
            types.BuiltinFunctionType,
            types.MethodWrapperType,
            types.WrapperDescriptorType,
            types.MethodDescriptorType,
            types.EllipsisType,
            types.NotImplementedType,
        ),
    )
)
_VIEWS: tuple[type, ...] = (type({}.keys()), type({}.values()), type({}.items()))
# How printed() writes a built-in container, as (opening, closing, empty), so that what it holds
# is printed by printed() too, rather than by the container's repr().
_BRACKETS: dict[int, tuple[str, str, str]] = {
    id(list): ("[", "]", "[]"),
    id(tuple): ("(", ")", "()"),
    id(set): ("{", "}", "set()"),
    id(frozenset): ("frozenset({", "})", "frozenset()"),
    id(dict): ("{", "}", "{}"),
    **{id(view): (f"{view.__name__}([", "])", f"{view.__name__}([])") for view in _VIEWS},
}
_GENERATORS: dict[int, str] = {  # how Python names the objects of each kind of generator
    id(types.GeneratorType): "generator",
    id(types.CoroutineType): "coroutine",
    id(types.AsyncGeneratorType): "async_generator",
}
_PLAIN = (str, int, float, bool, type(None), bytes)  # what an exception's message may show

Kind = Literal["seq", "map", "obj", "repr"]


@dataclass(slots=True)
class _Sent:
    """What an object looked like when it was last sent, to spot that it hasn't changed."""

    cls: type
    size: int
    parts: list[object]  # the live items; or the keys, then the values; or names, then values
    obj: HeapObject
    children: list[object]  # objects it refers to, so they stay in the heap
    check: str  # how heap() tells in place that it hasn't changed: see Serializer._check()
    first: list[object]  # parts split in two, so checking needs no slicing: the items, keys or
    second: list[object]  # names first, then the values (if any)


class Serializer:
    """Serialises the values of one run. Call value() for each root, then heap() once per step."""

    def __init__(
        self, *, max_items: int = MAX_ITEMS, max_objects: int = MAX_OBJECTS, v2: bool = False
    ) -> None:
        self.max_items, self.max_objects = max_items, max_objects
        self._ids: dict[int, int] = {}  # id() of a live object -> its trace id
        self._kept: list[object] = []  # holds every object seen, so id() is never reused
        self._refs: dict[int, Value] = {}  # one {"ref": id} per id, reused every time
        self._sent: dict[int, _Sent] = {}
        self._pending: list[object] = []
        self._last: dict[int, HeapObject] = {}  # the heap returned last time
        self._made = 0  # heap objects made so far, rather than reused
        # Per class, by id(): see _reader() and _check(). Each holds its class, which keeps the
        # id from being reused, and which a lookup checks it was given.
        self._through: dict[int, tuple[type, type | None]] = {}
        self._plain: dict[int, tuple[type, bool]] = {}
        # Format 2 (SPEC.md §5b.3) gives each object's class as an index in a table of classes:
        # objs[oid - 1] is the class object oid had when first seen, and heap objects carry c,
        # their class now. Format 1 heap objects carry only cls, the class's name.
        self.v2 = v2
        self.objs: list[int] = []
        self.classes: list[list[str]] = []  # [module, qualname], or with name if it differs
        self._class_rows: dict[int, tuple[type, int]] = {}  # id(class) -> (class, its index)

    def value(self, x: object) -> Value:
        """The trace value of x. An object is also queued for the next heap()."""
        t = type(x)  # exact types: subclasses such as IntEnum become objects
        if x is None or t is bool:
            return cast(Value, x)
        if t is int:
            n = cast(int, x)
            if -SAFE_INT <= n <= SAFE_INT:
                return n
            try:
                return {"bigint": str(n)}
            except ValueError:  # too long for Python to print: see sys.set_int_max_str_digits
                return self._ref(x)
        if t is float:
            f = cast(float, x)
            if not math.isfinite(f):
                return _NAN if math.isnan(f) else _INF if f > 0 else _NEG_INF
            # A JSON reader in the browser turns 1.0 into 1, and writes 1e-05 as 0.00001, so a
            # float it would print differently from Python keeps Python's text.
            text = repr(f)
            return {"float": text} if text.endswith(".0") or "e" in text else f
        if t is str:
            s = cast(str, x)
            return s if len(s) <= MAX_STR else s[:MAX_STR] + "…"
        return self._ref(x)

    def heap(self) -> dict[int, HeapObject]:
        """Every object queued since the last call, plus everything those objects refer to.

        An object that hasn't changed comes back as the very object sent last time, and if
        nothing has, so does the whole heap: don't change the dict this returns.
        """
        heap: dict[int, HeapObject] = {}
        pending, ids, sent_of, cap = self._pending, self._ids, self._sent.get, self.max_objects
        made, i = self._made, 0
        while i < len(pending):
            x: Any = pending[i]
            i += 1
            oid = ids[id(x)]
            if oid in heap:
                continue
            if len(heap) >= cap:
                if not self.v2:  # format 2 leaves them out: a reader shows a missing one as …
                    heap[oid] = self._skip(x)
                continue
            sent, cls = sent_of(oid), type(x)
            if sent is not None and cls is sent.cls:
                # Written out rather than called, since it runs for every object at every step.
                check = sent.check
                if check == "frozen":
                    same = True
                elif check == "items":
                    same = len(x) == sent.size and all(map(is_, x, sent.first))
                elif check == "map":
                    same = (
                        len(x) == sent.size
                        and all(map(is_, x.keys(), sent.first))
                        and all(map(is_, x.values(), sent.second))
                    )
                elif check == "dict":
                    fields = x.__dict__
                    same = (
                        len(fields) == sent.size
                        and all(map(is_, fields.keys(), sent.first))
                        and all(map(is_, fields.values(), sent.second))
                    )
                else:
                    same = False
                if same:
                    pending.extend(sent.children)
                    heap[oid] = sent.obj
                    continue
            heap[oid] = self._object(x, oid)
        self._pending = []
        if self._made == made and heap.keys() == self._last.keys():
            return self._last
        self._last = heap
        return heap

    def _skip(self, x: object) -> HeapObject:
        self._made += 1  # not the object it stood for last time, so the heap can't be reused
        return {
            "t": "repr",
            "cls": _name(type(x)),
            "v": f"(not shown: over {self.max_objects} objects)",
        }

    def _ref(self, x: object) -> Value:
        oid = self._ids.get(id(x))
        if oid is None:
            oid = self._new_id(x)
        self._pending.append(x)
        return self._refs[oid]

    def _new_id(self, x: object) -> int:
        """Give x its trace id, and keep it, so id(x) isn't reused while the run is recorded."""
        self._kept.append(x)
        oid = len(self._kept)
        self._ids[id(x)] = oid
        self._refs[oid] = {"ref": oid}
        if self.v2:
            self.objs.append(self.class_of(type(x)))
        return oid

    def class_of(self, cls: type) -> int:
        """cls's index in classes, added the first time a class is seen. Classes are matched
        by identity, so two classes with the same name get a row each."""
        known = self._class_rows.get(id(cls))
        if known is None or known[0] is not cls:
            known = self._class_rows[id(cls)] = (cls, len(self.classes))
            self.classes.append(_class_row(cls))
        return known[1]

    def label(self, x: object) -> Value:
        """x as a format 2 table gives it (SPEC.md §5b.7): a scalar as itself, a string cut at
        60 characters, a tuple or frozenset of up to 4 scalars as {"cls", "p"}, and anything
        else as a reference, with "p", a short printed form, for a small list, dict or set of
        scalars and for a class, function or module. A reference gives x an id without queuing
        it for the next heap(), so labels don't change what steps show."""
        t = type(x)
        if x is None or t is bool or t is float:
            return self.value(x)
        if t is int:
            n = cast(int, x)
            if -SAFE_INT <= n <= SAFE_INT:
                return n
            return {"cls": self.class_of(int), "p": _cut(printed(n), LABEL_PRINTED)}
        if t is str:
            s = cast(str, x)
            return s if len(s) <= LABEL_STR else s[:LABEL_STR] + "…"
        if (t is tuple or t is frozenset) and _few_scalars(x):
            return {"cls": self.class_of(t), "p": _cut(printed(x), LABEL_PRINTED)}
        oid = self._ids.get(id(x))
        if oid is None:
            oid = self._new_id(x)
        if ((t is list or t is dict or t is set) and _few_scalars(x)) or issubclass(t, _NAMED):
            return {"ref": oid, "p": _cut(printed(x), LABEL_PRINTED)}
        return self._refs[oid]

    def _object(self, x: object, oid: int) -> HeapObject:
        kind = _kind(x)
        if kind == "repr":
            self._made += 1
            shown: HeapObject = {"t": "repr", "cls": _name(type(x)), "v": printed(x)}
            if self.v2:
                shown["c"] = self.class_of(type(x))
            return shown
        size, parts = _parts(x, kind, self.max_items, self._reader(type(x)))
        sent = self._sent.get(oid)
        if (
            sent is not None
            and sent.cls is type(x)
            and sent.size == size
            and len(sent.parts) == len(parts)
            and all(map(is_, sent.parts, parts))
        ):
            self._pending.extend(sent.children)  # unchanged, though heap() couldn't tell in place
            return sent.obj
        start = len(self._pending)
        obj = self._build(x, kind, size, parts)
        if self.v2:
            obj["c"] = self.class_of(type(x))
        self._made += 1
        half = len(parts) // 2 if kind == "map" else size if kind == "obj" else len(parts)
        first, second, children = parts[:half], parts[half:], self._pending[start:]
        check = self._check(x, kind)
        self._sent[oid] = _Sent(type(x), size, parts, obj, children, check, first, second)
        return obj

    def _check(self, x: object, kind: Kind) -> str:
        """How heap() can tell, in place, that x hasn't changed: "frozen" if it can't change,
        "items", "map" or "dict" to compare what it holds now with what was sent, or "" if
        only rebuilding its parts can tell without running the program's code, as for a
        container that redefines how it's read, slots or a custom __getattribute__."""
        cls = type(x)
        if kind == "seq":
            if cls is tuple or cls is frozenset:
                return "frozen"
            return "" if self._reader(cls) else "items"
        if kind == "map":
            return "" if self._reader(cls) else "map"
        if issubclass(cls, tuple):
            return "frozen"  # a namedtuple, whose fields are its items
        known = self._plain.get(id(cls))
        if known is None or known[0] is not cls:
            ours = _mro(cls)[:-1]  # everything but object
            plain = not _slots(cls) and not any("__getattribute__" in _own(k) for k in ours)
            known = self._plain[id(cls)] = (cls, plain)
        return "dict" if known[1] else ""

    def _reader(self, cls: type) -> type | None:
        """The built-in class to read a container of cls through, if cls redefines in Python
        how it's read, or None to read it as it is. Kept per run, not for good, so the
        program's classes don't outlive it."""
        known = self._through.get(id(cls))
        if known is None or known[0] is not cls:
            known = self._through[id(cls)] = (cls, _through(cls))
        return known[1]

    def _build(self, x: object, kind: Kind, size: int, parts: list[object]) -> HeapObject:
        cls = _name(type(x))
        if kind == "obj":
            names, values = parts[:size], parts[size:]
            fields = {_field(k): self.value(v) for k, v in zip(names, values, strict=True)}
            return {"t": "obj", "cls": cls, "fields": fields}
        if kind == "map":
            half = len(parts) // 2
            pairs = zip(parts[:half], parts[half:], strict=True)
            obj: HeapObject = {
                "t": "map",
                "cls": cls,
                "items": [[self.value(k), self.value(v)] for k, v in pairs],
            }
        else:
            obj = {"t": "seq", "cls": cls, "items": [self.value(item) for item in parts]}
        if size > len(obj["items"]):
            obj["more"] = size - len(obj["items"])
        return obj


# What a label names by its printed form, as well as by its id: classes, functions, modules.
_NAMED = (type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType)


def _class_row(cls: type) -> list[str]:
    """A format 2 classes row: [module, qualname], with the name too if it isn't the last
    part of the qualname. Read through type's own descriptors, never a metaclass."""
    qualname = _exact_str(_QUALNAME.__get__(cls)) or "?"
    try:
        module = _exact_str(_MODULE.__get__(cls)) or "?"
    except AttributeError:  # its namespace has lost __module__
        module = "?"
    name = _name(cls)
    return [module, qualname] if qualname.rpartition(".")[2] == name else [module, qualname, name]


def _few_scalars(x: object) -> bool:
    """Whether a built-in collection holds at most 4 items, each a plain scalar (for a dict,
    its keys and values)."""
    items: Any = x
    if len(items) > 4:
        return False
    if type(x) is dict:
        return all(map(_plain, items.keys())) and all(map(_plain, items.values()))
    return all(map(_plain, items))


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[:width] + "…"


def _kind(x: object) -> Kind:
    """What x becomes in the heap, decided from its class, never by asking x itself."""
    cls = type(x)
    mro = _mro(cls)
    if _among(_ENVIRON, mro):
        return "repr"  # printed by name, since its fields hold every value
    if issubclass(cls, dict):
        return "map"
    if issubclass(cls, tuple) and type(_found(cls, "_fields")) is tuple:
        return "obj"  # a namedtuple reads better as named fields
    if issubclass(cls, _SEQS):
        return "seq"
    if issubclass(cls, _OPAQUE):
        return "repr"
    # A __dict__ descriptor is what makes x.__dict__ work. __dictoffset__ can be set when it
    # doesn't, as for asyncio's futures, which are clearer shown printed.
    if any("__dict__" in _own(klass) for klass in mro) or _slots(cls):
        return "obj"
    return "repr"


def _parts(x: Any, kind: Kind, limit: int, through: type | None) -> tuple[int, list[object]]:
    """The size of x and the live values that make up its shown part. through, if given, is the
    built-in class to read a container through, so its own redefinitions don't run."""
    if kind == "obj":
        names, values = _fields(x)
        return len(names), [*names, *values]
    if kind == "map":
        if through is None:
            return len(x), [*islice(x.keys(), limit), *islice(x.values(), limit)]
        return dict.__len__(x), [*islice(dict.keys(x), limit), *islice(dict.values(x), limit)]
    if through is None:
        return len(x), list(islice(x, limit))
    base: Any = through  # list, tuple, set, frozenset or deque
    return base.__len__(x), list(islice(base.__iter__(x), limit))


def _fields(x: Any) -> tuple[list[object], list[object]]:
    """An object's field names and values, read from where they're stored: a namedtuple's
    items, then the instance's __dict__ and its slots."""
    cls = type(x)
    if issubclass(cls, tuple):  # a namedtuple
        names = list(cast("tuple[object, ...]", _found(cls, "_fields")))
        del names[tuple.__len__(x) :]  # in case its _fields names more than it holds
        return names, [tuple.__getitem__(x, i) for i in range(len(names))]
    try:
        stored: dict[object, object] = object.__getattribute__(x, "__dict__")
    except AttributeError:
        stored = {}
    names, values = list(stored), list(stored.values())
    for name in _slots(cls):
        slot = _slot(cls, name)
        if name in stored or slot is None:
            continue
        try:
            values.append(slot.__get__(x, cls))
        except AttributeError:
            continue  # not set
        names.append(name)
    return names, values


def _field(name: object) -> str:
    """A field's name as text. It's a str but for a key put straight into an object's
    __dict__, which can be anything."""
    text = _exact_str(name)
    return text if text is not None else printed(name)


def _through(cls: type) -> type | None:
    """The built-in container class to read cls through if a Python class in its hierarchy
    redefines how it's read; None if its reading is all built in, or if cls isn't a built-in
    container at all, such as a linked list class with its own __len__ and __iter__, whose
    objects are read through their fields."""
    mro = _mro(cls)
    for klass in mro:
        if _among(klass, _CONTAINERS):
            return None
        defined = _own(klass)
        if any(type(defined.get(name)) is types.FunctionType for name in _READERS):
            return next((base for base in mro if _among(base, _CONTAINERS)), None)
    return None


def _slot(cls: type, name: str) -> types.MemberDescriptorType | None:
    """The descriptor that stores slot name, from the class that declared it."""
    for klass in _mro(cls):
        found = _own(klass).get(name)
        if type(found) is types.MemberDescriptorType:
            return found
    return None


def _digits(n: int) -> str:
    """An int too long to print, described by its number of digits."""
    bits = abs(n).bit_length()
    digits = int(bits * math.log10(2)) + 1
    if bits > 3_000_000:  # counting exactly would take a while
        return f"<int with about {digits:,} digits>"
    if 10 ** (digits - 1) > abs(n):
        digits -= 1
    return f"<int with {digits:,} digits>"


def _slots(cls: type) -> list[str]:
    """The slots cls's classes declare. A __slots__ that isn't a string or a built-in
    collection of them is passed over, since listing it would run its own code."""
    names: list[str] = []
    for klass in _mro(cls):
        declared: Any = _own(klass).get("__slots__", ())
        if type(declared) is str:
            declared = (declared,)
        elif not _among(type(declared), (tuple, list, dict, set, frozenset)):
            continue
        names += [name for name in declared if type(name) is str and name != "__dict__"]
    return names


def _mro(cls: type) -> tuple[type, ...]:
    """cls.__mro__, read without asking its metaclass."""
    return cast("tuple[type, ...]", _MRO.__get__(cls))


def _own(cls: type) -> Mapping[str, object]:
    """What cls itself defines, as vars(cls) gives it, read without asking its metaclass."""
    return cast("Mapping[str, object]", _OWN.__get__(cls))


def _found(cls: type, name: str) -> object:
    """What looking name up on cls finds in the classes of its MRO, or None, read without
    asking its metaclass."""
    for klass in _mro(cls):
        defined = _own(klass)
        if name in defined:
            return defined[name]
    return None


def _among(x: object, options: tuple[object, ...]) -> bool:
    """Whether x is one of options. Unlike `in`, this never asks x's class whether x equals
    one of them."""
    return any(x is option for option in options)


def _name(cls: type) -> str:
    """cls.__name__, read without asking its metaclass."""
    return _exact_str(_NAME.__get__(cls)) or "?"


def _dotted(cls: type) -> str:
    """cls named as Python prints it and its objects: module.QualifiedName, or the qualified
    name alone for a built-in class. Read without asking its metaclass."""
    qualname = _exact_str(_QUALNAME.__get__(cls)) or "?"
    try:
        module = _exact_str(_MODULE.__get__(cls))
    except AttributeError:  # its namespace has lost __module__
        module = None
    return qualname if module is None or module == "builtins" else f"{module}.{qualname}"


def _exact_str(text: object) -> str | None:
    """text as a plain str: itself, or a copy of a str subclass made without running any of
    the subclass's code; None if it isn't a string at all."""
    if type(text) is str:
        return text
    if issubclass(type(text), str):
        return str.__getitem__(cast(str, text), slice(None))
    return None


def printed(x: object) -> str:
    """x's printed form, as a trace shows an object it can't show part by part, or a call's
    result that no step held. It reads as Python prints x, but RunReel writes it, so none of
    the program's code runs: built-in values print as they always do, functions, methods,
    classes and modules by name, exceptions as Type(args), and any other object as
    <module.Class object>. It leaves out memory addresses and file paths, names an environment
    instead of listing it, and is cut to MAX_REPR characters."""
    text = without_addresses(_printed(x, set()))
    return text if len(text) <= MAX_REPR else text[:MAX_REPR] + "…"


def described(error: BaseException) -> str:
    """How a trace states an exception: "Type: message" as Python shows it, when a built-in
    __str__ prints the message from plain values, which are strings, numbers, bytes and None,
    or tuples of them. Otherwise printing it could run the program's own code, mid-recording,
    so it's stated as Type(args), from its arguments, as printed() writes them."""
    cls = type(error)
    if _str_built_in(cls) and _plain_parts(error):
        try:
            text = str(error)
        except Exception:  # such as an argument with too many digits to print
            pass
        else:
            text = without_addresses(text)
            return f"{_name(cls)}: {text}" if text else _name(cls)
    return printed(error)


def exception_text(error: BaseException) -> tuple[str, bool]:
    """Format 2's text for an exception (SPEC.md §5b.12), and whether it was built from its
    arguments: its message, as str() gives it, when a built-in __str__ prints it from plain
    values, which runs none of the program's code; otherwise Type(args), as printed() writes
    it. Without memory addresses, and cut to MAX_REPR characters."""
    if _str_built_in(type(error)) and _plain_parts(error):
        try:
            text = str(error)
        except Exception:  # such as an argument with too many digits to print
            pass
        else:
            return _cut(without_addresses(text), MAX_REPR), False
    return printed(error), True


def _str_built_in(cls: type) -> bool:
    """Whether the __str__ that cls uses is built into Python, not written in Python: the first
    class in its MRO that defines one wasn't made at run time."""
    for klass in _mro(cls):
        if "__str__" in _own(klass):
            return not _FLAGS.__get__(klass) & _HEAP_TYPE
    return False


def _plain_parts(error: BaseException) -> bool:
    """Whether all that a built-in __str__ prints of error is plain: its arguments, and for an
    OSError, also its number, message and file names, which it can be given apart from them."""
    args = _ARGS.__get__(error)
    if type(args) is not tuple or not all(map(_plain_arg, args)):
        return False
    return not issubclass(type(error), OSError) or all(
        _plain(part.__get__(error)) for part in _OS_PARTS
    )


def _plain_arg(x: object) -> bool:
    return _plain(x) or (type(x) is tuple and all(map(_plain, cast("tuple[object, ...]", x))))


def _plain(x: object) -> bool:
    return _among(type(x), _PLAIN)


def _printed(x: object, around: set[int]) -> str:
    """x printed; around holds the ids of the containers and exceptions being printed that
    hold x, so that one holding itself prints as Python's [...] does."""
    cls = type(x)
    if _among(_ENVIRON, _mro(cls)):
        return _environ(x)
    if id(cls) in _BRACKETS:
        return _printed_items(x, cls, around)
    if id(cls) in _REPRS:
        try:
            return repr(x)
        except ValueError:  # an int with too many digits to print
            return _digits(cast(int, x))
    if cls is types.MethodType:
        receiver = _printed(_SELF.__get__(x), around)
        return f"<bound method {_function(_FUNC.__get__(x))} of {receiver}>"
    if cls is types.FunctionType:
        return f"<function {_function(x)}>"
    if id(cls) in _GENERATORS:
        return f"<{_GENERATORS[id(cls)]} object {_exact_str(cast(Any, x).__qualname__) or '?'}>"
    if cls is types.CodeType:
        code = cast(types.CodeType, x)
        return f"<code object {_exact_str(code.co_name) or '?'}, line {code.co_firstlineno}>"
    if cls is types.FrameType:
        frame = cast(types.FrameType, x)
        return f"<frame, line {frame.f_lineno}, code {_exact_str(frame.f_code.co_name) or '?'}>"
    if issubclass(cls, type):
        return f"<class '{_dotted(cast(type, x))}'>"
    if issubclass(cls, types.ModuleType):
        return _module(x)
    if issubclass(cls, BaseException):
        return _exception(cast(BaseException, x), around)
    return f"<{_dotted(cls)} object>"


def _printed_items(x: Any, cls: type, around: set[int]) -> str:
    """A built-in container printed as repr() prints it, except that what it holds is printed
    by _printed(), and printing stops once it has passed MAX_REPR characters."""
    if id(x) in around:
        return "{...}" if cls is dict else "[...]"  # Python's form for a container in itself
    opening, closing, empty = _BRACKETS[id(cls)]
    if not len(x):
        return empty
    around.add(id(x))
    try:
        if cls is dict:
            items = (f"{_printed(k, around)}: {_printed(v, around)}" for k, v in x.items())
        else:
            items = (_printed(item, around) for item in x)
        parts: list[str] = []
        used = 0
        for part in items:
            parts.append(part)
            used += len(part) + 2
            if used > MAX_REPR:
                break
    finally:
        around.discard(id(x))
    if cls is tuple and len(x) == 1:
        closing = ",)"
    return opening + ", ".join(parts) + closing


def _function(func: object) -> str:
    """A function's qualified name, as it and a method made from it print it."""
    if type(func) is types.FunctionType or type(func) is types.BuiltinFunctionType:
        return _exact_str(cast(Any, func).__qualname__) or "?"
    return "?"


def _module(module: object) -> str:
    """A module, by name. Python would add the file it came from, which can show where the
    program lives."""
    namespace = _NAMESPACE.__get__(module)
    name = _exact_str(namespace.get("__name__")) if type(namespace) is dict else None
    return f"<module '{name or '?'}'>"


def _exception(error: BaseException, around: set[int]) -> str:
    """error as Python prints an exception, Type(args), from its arguments alone."""
    name = _name(type(error))
    args = _ARGS.__get__(error)
    if type(args) is not tuple:
        return f"{name}()"
    if id(error) in around:
        return f"{name}(...)"  # one of its arguments holds it
    around.add(id(error))
    try:
        if len(args) == 1:
            return f"{name}({_printed(args[0], around)})"
        return name + _printed_items(args, tuple, around)
    finally:
        around.discard(id(error))


def _environ(env: object) -> str:
    """An environment mapping, named without its values."""
    if env is os.environ:
        return "os.environ (values not recorded)"
    if env is getattr(os, "environb", None):
        return "os.environb (values not recorded)"
    return f"{_name(type(env))} (values not recorded)"
