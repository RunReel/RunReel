"""Iteration driven by built-ins and by hand: a class-based iterator, generators consumed by C
code, a throw() that `yield from` passes on, and generators collected while suspended."""


class Countdown:
    def __init__(self, start):
        self.n = start

    def __iter__(self):
        return self

    def __next__(self):
        if self.n <= 0:
            raise StopIteration
        self.n -= 1
        return self.n


def squares(n):
    for i in range(n):
        yield i * i


def inner():
    try:
        yield "a"
        yield "b"
    except KeyError:
        yield "caught inside"


def relay():
    got = yield from inner()
    return got


def held(n):
    try:
        yield n
    finally:
        pass


def main():
    seen = [x for x in Countdown(3)]
    total = sum(squares(4))
    pairs = list(zip(squares(3), Countdown(5)))
    hand = Countdown(2)
    first = next(hand)
    second = next(hand)
    try:
        next(hand)
    except StopIteration:
        done = True
    r = relay()
    relayed = [next(r), r.throw(KeyError("into relay"))]
    # Generators no variable holds, collected while suspended: outside a try, and inside one,
    # whose finally then runs. (A generator a variable held is kept alive by the recording.)
    next(squares(5))
    next(held(1))
    return seen, total, pairs, first, second, done, relayed
