

def test_generated_api_schema_is_current():
    """If this fails, run `npm run gen:api` in ui/ and commit the result."""
    from agentop.service.v3.openapi_export import render
    from tests.support import REPO_ROOT

    assert (REPO_ROOT / "ui/openapi.json").read_text() == render()
