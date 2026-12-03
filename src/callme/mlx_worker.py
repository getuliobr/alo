"""One shared worker thread for everything that runs on MLX (Whisper, Reverb).

MLX work from several threads at once is not safe, so speech-to-text and text-to-speech share
this single-thread executor.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")


async def run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(POOL, fn, *args)
