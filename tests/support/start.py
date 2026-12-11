import pytest


@pytest.fixture
def cwd(tmp_path):
    return str(tmp_path)
