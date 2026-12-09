"""Exceptions thrown into generators: caught and yielded again, passed back out, closing, and
generators thrown into or closed before they ever ran."""

done = []


def catcher():
    n = 0
    while True:
        try:
            yield n
        except KeyError:
            n += 10  # caught: carries on and yields again


def straight_back():
    while True:
        try:
            yield
        except ValueError:
            pass  # caught, and back at the very same yield


def passer():
    yield 1
    yield 2


def tidy():
    try:
        yield "open"
    finally:
        done.append("tidied")


def stubborn():
    try:
        yield 1
    except GeneratorExit:
        done.append("closing")
        raise


def main():
    c = catcher()
    first = next(c)
    after = c.throw(KeyError("k"))
    again = c.throw(KeyError("k2"))
    quick = straight_back()
    next(quick)
    quick.throw(ValueError("v1"))
    quick.throw(ValueError("v2"))
    p = passer()
    next(p)
    try:
        p.throw(IndexError("out"))
    except IndexError:
        out = "passed out"
    t = tidy()
    next(t)
    t.close()
    s = stubborn()
    next(s)
    s.close()
    unstarted = passer()
    try:
        unstarted.throw(TypeError("never ran"))
    except TypeError:
        pass
    passer().close()  # closing one that never ran
    return first, after, again, out, done
