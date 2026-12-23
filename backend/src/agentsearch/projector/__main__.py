import asyncio
import logging

from agentsearch.projector.loop import main

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
asyncio.run(main())
