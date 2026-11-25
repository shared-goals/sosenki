"""Import purity of src.main.

Importing src.main must not configure logging for the service log file:
tests import it for the FastAPI ``app`` object, and ``logs/server.log``
belongs to the live service user (a different OS user on the production
host). File logging is therefore set up in ``main()`` (the runtime entry
point), never at import time. Importing must also not raise for users who
cannot write the service log.
"""

import logging
from pathlib import Path

import src.main  # noqa: F401 -- the import side effects ARE the subject

SERVICE_LOG = (Path(__file__).resolve().parents[2] / "logs" / "server.log").resolve()


def test_importing_src_main_does_not_open_service_log():
    """Import must not attach a FileHandler targeting logs/server.log."""
    offenders = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.FileHandler)
        and Path(handler.baseFilename) == SERVICE_LOG
    ]
    assert not offenders, f"import attached handlers to the service log: {offenders}"
