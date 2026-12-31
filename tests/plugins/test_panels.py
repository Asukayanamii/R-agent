import pytest

from app.plugins.builtin.panels import Panel


def test_panel():
    spec = dict(name="spend", title="支出", columns=["项目", "元"], rows=[["a", 1]], metric=1)
    assert Panel(**spec).rows[0][1] == 1
    for patch in [
        dict(rows=[["x", "1"]]),
        dict(rows=[["x", float("nan")]]),
        dict(metric=2),
        dict(onclick="foo"),
        dict(columns=["x", "x"]),
    ]:
        with pytest.raises(ValueError):
            Panel(**(spec | patch))
