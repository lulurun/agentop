"""Limits for prompts directed to a terminal."""
import re

MAX_CHARS = 100_000
MAX_BYTES = 512 * 1024
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")
