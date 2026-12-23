import sys

from agentsearch_connectors.gdrive import HANDLERS
from agentsearch_connectors.protocol import main

sys.exit(main(HANDLERS))
