import pytest

from tomato.common.prompts import MissingVariables, find_variables, render
from tomato.common.scoring import score, validate_expected


def test_render_fills_once_and_reports_missing():
    messages = [{"role": "user", "content": "Hi {{ name }}, order {{order}}. {{name}}"}]
    assert find_variables(messages) == ["name", "order"]
    out = render(messages, {"name": "{{order}}", "order": 7})
    assert out[0]["content"] == "Hi {{order}}, order 7. {{order}}"
    with pytest.raises(MissingVariables, match="order"):
        render(messages, {"name": "A"})


@pytest.mark.parametrize(
    ("output", "expected", "value"),
    [
        (" Refund ", {"equals": "refund"}, 1),
        ("no refund", {"equals": "refund"}, 0),
        ("42", {"equals": 42}, 1),
        ("We are sorry, ₹250 is back", {"contains": ["Sorry", "₹300"]}, 0.5),
        ("I guarantee it", {"not_contains": ["guarantee"]}, 0),
        ('```json\n{"a": 1.0, "b": "X"}\n```', {"json": {"a": 1, "b": "x"}}, 1),
        ('{"items": [{"l": 2}, {"l": 1}]}', {"json": {"items": [{"l": 1}, {"l": 2}]}}, 1),
        ('{"items": [{"l": 1}, {"l": 1}]}', {"json": {"items": [{"l": 1}, {"l": 2}]}}, 0),
        ('{"ok": 1}', {"json": {"ok": True}}, 0),
        ("not json", {"json": {"a": 1}}, 0),
        ("[1]", {"json": {"a": 1}}, 0),
    ],
)
def test_score(output, expected, value):
    validate_expected(expected)
    got, passed, checks = score(output, expected)
    assert got == value and passed == (value == 1) and checks


@pytest.mark.parametrize(
    "expected", [{}, {"contains": []}, {"match": "x"}, {"contains": "x"}, {"json": [1]}]
)
def test_bad_expected_is_refused(expected):
    with pytest.raises(ValueError):
        validate_expected(expected)
