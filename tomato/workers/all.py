"""Both background workers in one process, for small deployments."""
import asyncio
import logging

from . import evals, traces


async def main():
    await asyncio.gather(traces.main(), evals.main())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
