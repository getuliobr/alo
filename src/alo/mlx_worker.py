"""One shared worker thread for everything that runs on MLX (Parakeet or Whisper, Reverb).

MLX work from several threads at once is not safe, so speech-to-text and text-to-speech share
this single-thread executor.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

# MLX keeps freed GPU buffers for reuse and never gives them back by itself. Every sentence has another
# length, so without a limit the daemon grew past 11 GB in half an hour of calls and swapped the Mac.
CACHE_LIMIT = 512 * 2**20


def _init() -> None:
    try:
        import mlx.core as mx
    except ImportError:  # the tests and the fallback engines run without it
        return
    mx.set_cache_limit(CACHE_LIMIT)


POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx", initializer=_init)


async def run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(POOL, fn, *args)
