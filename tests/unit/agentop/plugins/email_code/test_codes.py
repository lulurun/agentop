import pytest

from tests.support.email_code import _module

codes_mod = _module("codes")


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_a_code_runs_out_after_ten_minutes():
    clock = Clock()
    codes = codes_mod.Codes(clock)
    request, code = codes.issue()
    clock.now += 599
    assert codes.check(request, " ".join(code))  # spaces typed in are fine
    clock.now += 60
    request, code = codes.issue()
    clock.now += 601
    assert not codes.check(request, code)


def test_only_five_codes_an_hour_and_a_new_one_replaces_the_last():
    clock = Clock()
    codes = codes_mod.Codes(clock)
    first, first_code = codes.issue()
    for _ in range(4):
        clock.now += 61
        codes.issue()
    clock.now += 61
    with pytest.raises(codes_mod.TooSoon):
        codes.issue()
    assert not codes.check(first, first_code)
    clock.now += 3600
    codes.issue()
