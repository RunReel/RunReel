"""Exceptions met by with, @contextmanager, finally, and try statements with several clauses
or one inside another."""

import contextlib

log = []


class Guard:
    def __enter__(self):
        log.append("enter")
        return self

    def __exit__(self, kind, error, traceback):
        log.append("exit")
        return kind is KeyError  # swallows a KeyError only


@contextlib.contextmanager
def managed(name):
    log.append(f"open {name}")
    try:
        yield name
    finally:
        log.append(f"close {name}")


def fail(kind, text):
    raise kind(text)


def guarded(kind):
    with Guard():
        fail(kind, "in with")
    return "after with"


def replaced():
    try:
        fail(ValueError, "first")
    finally:
        fail(RuntimeError, "replaces it")


def clauses(kind):
    try:
        fail(kind, "which clause")
    except KeyError:
        return "key"
    except (ValueError, TypeError) as error:
        return type(error).__name__
    except Exception:
        pass
    return "swallowed"


def nested():
    try:
        try:
            fail(ValueError, "inner")
        except KeyError:
            return "wrong clause"
        finally:
            log.append("inner finally")
    except ValueError:
        try:
            fail(TypeError, "while handling")
        except TypeError as error:
            return error.__context__ is not None


def main():
    results = [guarded(KeyError)]
    try:
        guarded(ValueError)
    except ValueError:
        results.append("passed through with")
    with managed("a") as name:
        results.append(name)
    try:
        with managed("b"):
            fail(IndexError, "inside managed")
    except IndexError:
        results.append("managed passed it on")
    try:
        replaced()
    except RuntimeError:
        results.append("replaced")
    results += [clauses(KeyError), clauses(TypeError), clauses(LookupError), nested()]
    return results, log
