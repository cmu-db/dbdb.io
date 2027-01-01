"""Extra log level for output too long for normal debugging."""
import logging

# Below DEBUG: full LLM prompts and page contents. Shown with --debug --debug.
TRACE = 5
logging.addLevelName(TRACE, 'TRACE')
