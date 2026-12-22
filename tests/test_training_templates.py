from app.training import templates as TR


def test_excluded_plank_replaced_by_swap():
    plan = TR.build_session("full_body", 60, "normal", ["Правое колено"], ["plank", "push_up"])
    keys = [e.key for e in plan.exercises]
    assert "plank" not in keys
    assert "dead_bug" in keys
    assert len(keys) == len(TR.TEMPLATES["full_body"])


def test_alias_pull_up_blocks_gravitron_swap():
    assert TR.swap_for("lat_pulldown", [], {"lat_pulldown"}, ["pull_up"]) is None
    assert TR.swap_for("lat_pulldown", [], {"lat_pulldown"}).key == "assisted_pullup"


def test_push_up_alias_skips_pushup_swap():
    alt = TR.swap_for("chest_press", [], {"chest_press", "db_press"}, ["push_up"])
    assert alt is None


def test_no_exclusions_keeps_template():
    plan = TR.build_session("full_body", 60, "normal", [])
    assert [e.key for e in plan.exercises] == list(TR.TEMPLATES["full_body"])
