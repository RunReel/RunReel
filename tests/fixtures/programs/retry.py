"""asyncio: a retry loop around one await, an async generator, and a task cancelled while it
waits."""

import asyncio

attempts = []


async def flaky(n):
    await asyncio.sleep(0)
    attempts.append(n)
    if n < 2:
        raise ConnectionError(f"attempt {n} failed")
    return f"ok after {n}"


async def with_retries():
    for n in range(5):
        try:
            return await flaky(n)
        except ConnectionError:
            await asyncio.sleep(0)
    return "gave up"


async def ticks(n):
    for i in range(n):
        await asyncio.sleep(0)
        yield i


async def collect():
    return [i async for i in ticks(3)]


async def sleepy():
    try:
        await asyncio.sleep(10)
    except asyncio.CancelledError:
        return "cancelled"


async def cancel_one():
    task = asyncio.ensure_future(sleepy())
    await asyncio.sleep(0)
    task.cancel()
    return await task


async def everything():
    return await with_retries(), await collect(), await cancel_one()


def main():
    return asyncio.run(everything()), attempts
