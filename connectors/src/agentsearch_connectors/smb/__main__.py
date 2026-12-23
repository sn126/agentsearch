import sys

from agentsearch_connectors.protocol import main
from agentsearch_connectors.smb import HANDLERS

sys.exit(main(HANDLERS))
