import math


def lowest(a, key=abs):
    best, low = 0, math.inf
    for i in range(len(a)):
        if key(a[i]) < low:
            best, low = i, key(a[i])
    return best


def front(a, log):
    m = lowest(a)
    a[0], a[m] = a[m], a[0]
    log.append(m)
    return a


def ticks(n):
    for i in range(n):
        try:
            yield i
        except KeyError:
            pass


def check(token):
    if not token:
        raise ValueError("empty")
    return len(token)


def demo(api_token):
    a = front([3, -1], [])
    clock = ticks(2)
    first = next(clock)
    second = clock.throw(KeyError("late"))
    rest = list(clock)
    try:
        check("")
    except ValueError:
        pass
    return len(api_token) + first + second + len(rest)
