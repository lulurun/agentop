import pytest

from tests.support.viewer import PNG


def test_a_large_image_is_refused(tmp_path):
    from agentop.plugins.viewer import read_image

    path = tmp_path / "big.png"
    path.write_bytes(PNG * 10)
    with pytest.raises(ValueError, match="larger than"):
        read_image(path, max_bytes=100)


def test_long_files_end_on_a_whole_line(tmp_path):
    from agentop.plugins.viewer import read_text

    path = tmp_path / "long.txt"
    path.write_text("".join(f"line {i}\n" for i in range(1000)))
    result = read_text(path, max_bytes=100)
    assert result["truncated"] is True
    assert result["text"].endswith("\n") and len(result["text"]) <= 100
