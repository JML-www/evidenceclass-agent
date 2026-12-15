"""The provider's array-wrapped JSON root is normalised, but only narrowly.

Measured behaviour: ``glm-4v-flash`` answers a structured request with
``[ {...} ]`` — one array containing the exact object that was asked for.  Before
this normalisation the adapter rejected it as "root must be an object", failing a
call whose payload was correct in every field.

The narrowness matters as much as the unwrap: a list with two elements means the
model really did return two answers, and picking the first would hide that.
"""

from packages.model_gateway.openai_compatible import _unwrap_single_object_root


def test_single_object_array_is_unwrapped():
    payload = {"text": "ok"}

    assert _unwrap_single_object_root([payload]) == payload


def test_object_root_is_returned_unchanged():
    payload = {"text": "ok"}

    assert _unwrap_single_object_root(payload) is payload


def test_multi_element_array_is_not_collapsed():
    """Two answers must stay two answers; choosing one would fabricate a result."""

    first = {"text": "a"}
    second = {"text": "b"}
    parsed = [first, second]

    assert _unwrap_single_object_root(parsed) is parsed


def test_array_of_non_objects_is_not_unwrapped():
    parsed = ["just a string"]

    assert _unwrap_single_object_root(parsed) is parsed


def test_empty_array_is_not_unwrapped():
    parsed: list[object] = []

    assert _unwrap_single_object_root(parsed) is parsed
