import asyncio
import os
import time

from biggallery import pool as pool_mod, thumbs, vfs


class Crash:
    def __reduce__(self):
        return (os._exit, (3,))


class Hang:
    def __reduce__(self):
        return (time.sleep, (30,))


def run(coro):
    return asyncio.run(coro)


def test_runs_jobs_and_survives_crash_and_timeout(tree):
    async def scenario():
        p = pool_mod.WorkerPool(2, deadline=2.0)
        await p.start()
        try:
            good = thumbs.ThumbJob(vfs.FileSource(0, str(tree), ('top_2.jpg',)), 64)
            results = await asyncio.gather(*(p.run(good) for _ in range(4)))
            assert all(isinstance(r, thumbs.ThumbResult) for r in results)
            crashed = await p.run(Crash())
            assert isinstance(crashed, thumbs.JobError) and crashed.kind == pool_mod.ERR_CRASH
            hung, other = await asyncio.gather(p.run(Hang()), p.run(good))
            assert hung.kind == pool_mod.ERR_TIMEOUT and isinstance(other, thumbs.ThumbResult)
            again = await asyncio.wait_for(p.run(good), 20)
            assert isinstance(again, thumbs.ThumbResult)
            assert p.stats()['workers'] == 2
        finally:
            await p.close()
    run(scenario())


def test_unknown_job_is_an_error_not_a_crash():
    async def scenario():
        p = pool_mod.WorkerPool(1)
        await p.start()
        try:
            result = await p.run(('not', 'a job'))
            assert isinstance(result, thumbs.JobError) and result.kind == thumbs.ERR_DECODE
        finally:
            await p.close()
    run(scenario())


def test_dead_idle_worker_yields_an_error_not_an_exception(tree):
    async def scenario():
        p = pool_mod.WorkerPool(1, deadline=5.0)
        await p.start()
        try:
            for w in list(p._workers):
                w.process.kill()
                w.process.join(5)
            good = thumbs.ThumbJob(vfs.FileSource(0, str(tree), ('top_2.jpg',)), 64)
            first = await asyncio.wait_for(p.run(good), 20)
            assert isinstance(first, (thumbs.JobError, thumbs.ThumbResult))
            second = await asyncio.wait_for(p.run(good), 20)
            assert isinstance(second, thumbs.ThumbResult)
        finally:
            await p.close()
    run(scenario())
