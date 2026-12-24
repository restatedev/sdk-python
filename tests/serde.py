from restate.serde import BytesSerde


def test_bytes_serde():
    s = BytesSerde()
    assert bytes(range(20)) == s.serialize(bytes(range(20)))


def test_extract_core_type_optional():
    from typing import Optional, Union

    from restate.types import extract_core_type

    kind, tpe = extract_core_type(Optional[int])  # noqa: UP045
    assert kind == "optional"
    assert tpe is int

    kind, tpe = extract_core_type(Union[int, None])  # noqa: UP007
    assert kind == "optional"
    assert tpe is int

    kind, tpe = extract_core_type(str | None)
    assert kind == "optional"
    assert tpe is str

    kind, tpe = extract_core_type(None | str)
    assert kind == "optional"
    assert tpe is str

    for t in [int, str, bytes, dict, list, None]:
        kind, tpe = extract_core_type(t)
        assert kind == "simple"
        assert tpe is t


def test_non_union_generic_is_not_optional():
    from restate.types import extract_core_type

    annotation = tuple[str, type(None)]
    assert extract_core_type(annotation) == ("simple", annotation)


def test_tuple_handler_annotation_keeps_its_default_serde():
    from inspect import signature

    from pydantic import BaseModel
    from restate.handler import HandlerIO, update_handler_io_with_type_hints
    from restate.serde import DefaultSerde

    class Item(BaseModel):
        value: int

    def handle(ctx, value: tuple[Item, type(None)]) -> tuple[Item, type(None)]:
        return value

    io = HandlerIO(
        accept="application/json",
        content_type="application/json",
        input_serde=DefaultSerde(),
        output_serde=DefaultSerde(),
    )
    update_handler_io_with_type_hints(io, signature(handle))

    assert isinstance(io.input_serde, DefaultSerde)
    assert isinstance(io.output_serde, DefaultSerde)
    assert io.input_type.annotation == tuple[Item, type(None)]
    assert io.input_serde.deserialize(b'[{"value": 1}, null]') == [{"value": 1}, None]
