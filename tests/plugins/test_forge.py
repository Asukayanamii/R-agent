import pytest

from app.plugins.tool_spec import ToolSpec


def sample(**kwargs):
    defaults = dict(
        name="clean",
        title="整理",
        steps=["strip", "upper", "unique_lines", "sort_lines"],
        examples=[dict(source=" b\na\nb ", expected="A\nB")],
    )
    return ToolSpec.model_validate(defaults | kwargs)


def test_generate():
    assert sample().run(" b\r\na ") == "A\nB"
    spec = sample(
        steps=["lookup", "count"], entries={"x": "abc"}, examples=[dict(source="x", expected="3")]
    )
    assert spec.run("missing") == "0"


@pytest.mark.parametrize(
    "invalid",
    [
        dict(steps=["eval"]),
        dict(code="1"),
        dict(steps=["count"]),
        dict(examples=[]),
        dict(name="../a"),
    ],
)
def test_invalid(invalid):
    with pytest.raises(ValueError):
        sample(**invalid)
