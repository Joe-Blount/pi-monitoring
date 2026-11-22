"""The words for a shed level, which a person picks and the controller
holds."""

from monitoring.control import levels

DAY = {"type": "clock", "on_from": 5 * 60, "on_to": 22 * 60}
NIGHT = {"type": "clock", "on_from": 20 * 60, "on_to": 6 * 60}
NEVER = {"type": "never"}


def ladder(*schedules):
    return {"tiers": [{"below_pct": 50 - 10 * index, "schedule": schedule}
                      for index, schedule in enumerate(schedules)]}


def test_no_step_latched_reads_always_on():
    assert levels.describe([]) == "Always on"


def test_a_level_is_named_by_what_the_load_does_while_it_is_held():
    held = ladder(DAY, NEVER)["tiers"]
    assert levels.describe(held[:1]) == (
        "Day only (on 05:00 to 22:00, off at night)")
    assert levels.describe(held) == "Off to save battery"


def test_a_level_names_the_deepest_step_and_what_cuts_it_further():
    held = ladder(DAY, NIGHT)["tiers"]
    words = levels.describe(held)
    assert words.startswith("Night only")
    assert "only while 05:00 to 22:00" in words


def test_the_choices_leave_out_nothing_latched_and_list_each_level():
    steps = levels.choices(ladder(DAY, NEVER))
    assert [level for level, _ in steps] == [1, 2]
    assert steps[1][1] == "Off to save battery"
    assert all("Always on" not in words for _, words in steps)


def test_two_levels_with_the_same_words_are_one_choice_the_shallower():
    steps = levels.choices(ladder(NEVER, NEVER))
    assert steps == [(1, "Off to save battery")]
