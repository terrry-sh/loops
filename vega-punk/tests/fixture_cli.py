"""Use an in-process model fixture for the transport tests."""

import sys
from unittest.mock import patch

from fixture_model import DemoModel, open_workspace

from vega_punk.cli import main

if __name__ == "__main__":
    if sys.argv[1] == "acp":
        with (
            patch("vega_punk.acp_server.open_workspace", open_workspace),
            patch("vega_punk.cli._model_config", return_value=None),
        ):
            main()
    else:
        with patch("vega_punk.runtime.endpoint_model", return_value=DemoModel()):
            main()
