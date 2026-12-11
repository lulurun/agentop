import pytest

from agentop.plugins.relay import results


@pytest.mark.parametrize("name, key", [
    ("P7_M1A4_x.md", (7, "M1A4")), ("P7_M1A10_x", (7, "M1A10")), ("P7_M1A1_", None), ("P07_M1A1_x", None),
    ("P7_M1A1-2_x", None), ("p7_m1a1_x", None), ("P7_M1A1x", None),
])
def test_prefix_key_is_exact(name, key):
    assert results.prefix_key(name) == key
