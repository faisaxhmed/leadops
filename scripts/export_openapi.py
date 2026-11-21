"""Write the web API's OpenAPI document, from which the frontend's types are generated.

Run from the repository root:
    uv run python scripts/export_openapi.py frontend/src/api/openapi.json
then in frontend/: npm run types

The application is created with placeholder services that are never called, so
nothing is read, started or contacted.
"""

import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from leadops.api.app import Services, create_app
from leadops.api.security import local_hosts


def _unused(*args: Any) -> Any:
    raise RuntimeError("not used while exporting the API description")


def openapi_document() -> dict[str, Any]:
    services = Services(
        db_path=Path("unused.db"),
        ttl=timedelta(hours=24),
        open_tools=_unused,
        inbox=_unused,
        processor=_unused,
        max_messages=1,
        list_limit=1,
    )
    return create_app(services, hosts=local_hosts(8000)).openapi()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: export_openapi.py OUTPUT", file=sys.stderr)
        return 2
    text = json.dumps(openapi_document(), indent=2, sort_keys=True) + "\n"
    Path(argv[0]).write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
