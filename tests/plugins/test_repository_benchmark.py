import json

import pytest

from benchmarks.repository import choose


def test_patch_choices():
    choices = dict(step="increment", cutoff="at_least", ranking="descending")
    assert choose(json.dumps(choices))["step"] == 'step=item["step"] + 1'
    for data in ({}, dict(choices, command="test"), dict(choices, step="a+b"), []):
        with pytest.raises(ValueError):
            choose(json.dumps(data))
