"""The frontend's API types are generated from the API description kept in the
frontend; it must match the API as it is, so the screens are typed against real data."""

import importlib.util
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
STORED = ROOT / "frontend" / "src" / "api" / "openapi.json"


def openapi_document() -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location(
        "export_openapi", ROOT / "scripts" / "export_openapi.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.openapi_document()


def test_the_frontend_api_description_matches_the_api() -> None:
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    assert stored == json.loads(json.dumps(openapi_document())), (
        "Regenerate: uv run python scripts/export_openapi.py frontend/src/api/openapi.json, "
        "then npm run types in frontend/"
    )


def test_the_generated_types_cover_the_screen_fields() -> None:
    types = (ROOT / "frontend" / "src" / "api" / "schema.d.ts").read_text(encoding="utf-8")
    for field in ("next_step", "next_row_id", "resolution", "enquiries_by_stage", "updated_at"):
        assert field in types
