from wise.power import is_on_battery


def test_battery_policy_does_not_treat_unknown_or_no_battery_as_battery():
    def read(ac, flags, ok=1):
        def fill(pointer):
            pointer.contents.ac_line = ac
            pointer.contents.battery_flag = flags
            return ok
        return fill

    assert is_on_battery(read(0, 8))
    assert not is_on_battery(read(1, 8))
    assert not is_on_battery(read(255, 8))
    assert not is_on_battery(read(0, 128))
    assert not is_on_battery(read(0, 8, 0))
