"""Load workspace instructions from a bounded, regular UTF-8 file."""

import os
import stat
from pathlib import Path

MAX_INSTRUCTIONS_BYTES = 32768


def project_instructions(root: Path) -> str:
    path = root / "AGENTS.md"
    try:
        path = path.resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError("Workspace AGENTS.md resolves outside the workspace")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Workspace AGENTS.md must be a regular file")
        data = source.read(MAX_INSTRUCTIONS_BYTES + 1)
    if len(data) > MAX_INSTRUCTIONS_BYTES:
        raise ValueError("Workspace AGENTS.md exceeds 32 KiB")
    try:
        return data.decode("utf-8").strip()
    except UnicodeError as error:
        raise ValueError("Workspace AGENTS.md must contain UTF-8 text") from error
