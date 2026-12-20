import pytest

from doctorly.agents import tools as agent_tools


@pytest.fixture(autouse=True)
def _clear_specialty_catalog_cache():
    """The active-specialty catalog is cached per process; tests swap the
    database underneath it, so start every test with an empty cache."""
    agent_tools.clear_catalog_cache()
    yield
    agent_tools.clear_catalog_cache()
