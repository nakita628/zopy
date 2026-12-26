"""Schemas that contain themselves: values of any depth, and unions whose options read the same values."""

import copy
import json
import sysconfig
import threading
from typing import Any

import pytest

from zopy import z

# The smallest stack that Python gives to a thread, in MB.
SMALL_STACK = 1 if "musl" in str(sysconfig.get_config_var("SOABI")) else 2


def on_a_small_stack(fn):
    """``fn()`` in a thread with a small stack: what overflows it ends the whole test run."""
    result = []

    def run():
        try:
            result.append(fn())
        except BaseException as error:
            result.append(error)

    before = threading.stack_size(SMALL_STACK * 1024 * 1024)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(before)
    thread.join()
    if isinstance(result[0], BaseException):
        raise result[0]
    return result[0]


# --------------------------------------------------------------------------- #
# Depth
# --------------------------------------------------------------------------- #


def in_objects(wrap):
    class Tree(z.Object):
        child = wrap(z.lazy(lambda: Tree))

    return Tree, lambda child: {"child": child}, None


def array():
    Tree = z.array(z.lazy(lambda: Tree))
    return Tree, lambda child: [child], []


def tuple_():
    Tree = z.tuple((z.lazy(lambda: Tree).nullable(),))
    return Tree, lambda child: [child], None


def record():
    Tree = z.record(z.string(), z.lazy(lambda: Tree))
    return Tree, lambda child: {"child": child}, {}


def map_():
    Tree = z.map(z.string(), z.lazy(lambda: Tree))
    return Tree, lambda child: {"child": child}, {}


def set_():
    Tree = z.set(z.lazy(lambda: Tree))
    return Tree, lambda child: frozenset([child]), frozenset()


def catchall():
    class Tree(z.Object, catchall=z.lazy(lambda: Tree)):
        pass

    return Tree, lambda child: {"child": child}, {}


def union():
    Tree = z.union([z.number(), z.array(z.lazy(lambda: Tree))])
    return Tree, lambda child: [child], 1


def discriminated():
    class Node(z.Object):
        kind = z.literal("node")
        child = z.lazy(lambda: Tree)

    class Leaf(z.Object):
        kind = z.literal("leaf")

    Tree = z.discriminatedUnion("kind", [Node, Leaf])
    return Tree, lambda child: {"kind": "node", "child": child}, {"kind": "leaf"}


CONTAINERS = {
    "array": array,
    "tuple": tuple_,
    "record": record,
    "map": map_,
    "set": set_,
    "catchall": catchall,
    "union": union,
    "discriminated union": discriminated,
    "object": lambda: in_objects(lambda s: s.nullable()),
    "optional": lambda: in_objects(lambda s: s.nullable().optional()),
    "default": lambda: in_objects(lambda s: s.nullable().default(None)),
    "catch": lambda: in_objects(lambda s: s.nullable().catch(None)),
    "nonoptional": lambda: in_objects(lambda s: s.nullable().optional().nonoptional().nullable()),
    "pipe": lambda: in_objects(lambda s: z.any().pipe(s.nullable())),
    "codec": lambda: in_objects(
        lambda s: z.codec(z.any(), s.nullable(), decode=lambda v: v, encode=lambda v: v)
    ),
}


def nested(levels, wrap, leaf):
    value = leaf
    for _ in range(levels):
        value = wrap(value)
    return value


@pytest.mark.parametrize("container", CONTAINERS)
def test_a_value_nested_too_deeply_is_a_recursion_error(container):
    if container == "set":
        pytest.skip("Python cannot hash a frozenset of this depth")
    schema, wrap, leaf = CONTAINERS[container]()
    value = nested(100_000, wrap, leaf)
    for parse in (schema.parse, schema.safeParse, schema.encode, schema.safeEncode):
        with pytest.raises(RecursionError):
            on_a_small_stack(lambda parse=parse: parse(value))


@pytest.mark.parametrize("container", CONTAINERS)
def test_two_hundred_levels_fit_on_a_small_stack(engine, container):
    if engine == "python":
        pytest.skip("Python's own recursion limit comes first")
    schema, wrap, leaf = CONTAINERS[container]()
    value = nested(200, wrap, leaf)
    result = on_a_small_stack(lambda: schema.safeParse(value))
    assert result.success


def test_every_wrapper_at_once_fits_two_hundred_levels(engine):
    if engine == "python":
        pytest.skip("Python's own recursion limit comes first")

    class Node(z.Object):
        kind = z.literal("node")
        child = z.lazy(lambda: Tree).nullable().optional().default(None)  # pyright: ignore[reportArgumentType]

    class Other(z.Object):
        kind = z.literal("other")
        child = z.lazy(lambda: Tree).nullable().optional().default(None)  # pyright: ignore[reportArgumentType]

    Tree = z.union([Other, Node])
    value = nested(200, lambda child: {"kind": "node", "child": child}, None)
    assert on_a_small_stack(lambda: Tree.safeParse(value)).success


def test_a_schema_that_only_wraps_itself_is_a_recursion_error():
    Loop = z.lazy(lambda: Loop.nullable())
    with pytest.raises(RecursionError):
        on_a_small_stack(lambda: Loop.safeParse(1))


def test_a_parse_inside_a_transform_counts_too():
    class Tree(z.Object):
        child = z.any().transform(lambda child: child if child is None else Tree.parse(child))

    value = nested(100_000, lambda child: {"child": child}, None)
    with pytest.raises(RecursionError):
        on_a_small_stack(lambda: Tree.parse(value))
    # The limit is for one parse at a time: the next one starts afresh.
    assert Tree.safeParse({"child": {"child": None}}).success


# --------------------------------------------------------------------------- #
# Unions
# --------------------------------------------------------------------------- #


class ExplodedError(Exception):
    """A leaf was validated more often than there are values."""


def counted(ok):
    """The schema of a leaf that counts how often it is validated, and stops a test that would not end."""
    seen = []

    def check(value):
        seen.append(value)
        if len(seen) > 1000:
            raise ExplodedError
        return ok

    return z.int().refine(check, "bad leaf"), seen


def options(child_a, child_b):
    class A(z.Object):
        kind = z.literal("a")
        child = child_a

    class B(z.Object):
        kind = z.literal("b")
        child = child_b

    return A, B


def of(make):
    """``Tree = make([A, B, leaf])``, both classes holding a ``Tree``."""

    def build(leaf):
        A, B = options(z.lazy(lambda: Tree), z.lazy(lambda: Tree))
        Tree = make([A, B, leaf])
        return Tree

    return build


def recursion_first(leaf):
    class A(z.Object):
        child = z.lazy(lambda: Tree)
        kind = z.literal("a")

    class B(z.Object):
        child = z.lazy(lambda: Tree)
        kind = z.literal("b")

    Tree = z.union([A, B, leaf])
    return Tree


def two_unions(leaf):
    A, B = options(z.lazy(lambda: Left), z.lazy(lambda: Right))
    Left = z.union([A, B, leaf])
    Right = z.union([A, B, leaf])
    return Left


def a_union_of_its_own_in_each_class(leaf):
    A, B = options(z.lazy(lambda: z.union([A, B, leaf])), z.lazy(lambda: z.union([A, B, leaf])))
    return z.union([A, B, leaf])


def inside_other_schemas(leaf):
    A, B = options(
        z.lazy(lambda: z.union([Tree, z.string()])).optional(),
        z.lazy(lambda: z.union([z.string(), Tree])).nullable().default(None),
    )
    Tree = z.union([A, B, leaf])
    return Tree


def copied(value):
    return dict(value) if isinstance(value, dict) else value


def function_after_the_child(make):
    """The function of the first option gets a list after the nested value was validated."""

    def build(leaf):
        class A(z.Object):
            child = z.lazy(lambda: Tree)
            tags = z.array(z.string()).refine(lambda value: True)
            kind = z.literal("a")

        class B(z.Object):
            child = z.lazy(lambda: Tree)
            kind = z.literal("b")

        Tree = make([A, B, leaf])
        return Tree

    return build


def with_codec(members):
    return z.codec(z.any(), z.union(members), decode=copied, encode=copied)


UNIONS = {
    "union": of(z.union),
    "xor": of(z.xor),
    "recursion first": recursion_first,
    "two unions": two_unions,
    "a union of its own in each class": a_union_of_its_own_in_each_class,
    "inside other schemas": inside_other_schemas,
    "refined": of(lambda members: z.union(members).refine(lambda value: True)),
    "transformed": of(lambda members: z.union(members).transform(lambda value: value)),
    "readonly": of(lambda members: z.union(members).readonly()),
    "preprocess": of(lambda members: z.preprocess(copied, z.union(members))),
    "codec": of(with_codec),
    "function": function_after_the_child(z.union),
    "function, xor": function_after_the_child(z.xor),
    "function, preprocess": function_after_the_child(lambda m: z.preprocess(copied, z.union(m))),
    "function, copy": function_after_the_child(lambda m: z.preprocess(copy.deepcopy, z.union(m))),
    "function, codec": function_after_the_child(with_codec),
}


def row(child):
    return {"kind": "b", "child": child, "tags": ["x"]}


def child_of(value: Any) -> Any:
    return value["child"] if isinstance(value, dict) else value.child


@pytest.mark.parametrize("shape", UNIONS)
@pytest.mark.parametrize("ok", [True, False])
def test_a_recursive_union_does_not_validate_a_value_for_each_way_to_it(shape, ok):
    leaf, seen = counted(ok)
    Tree = UNIONS[shape](leaf)
    result = Tree.safeParse(nested(30, row, 1))
    assert result.success is ok
    # 2**30 ways lead to the leaf. A function can change what an option gave: then it is made again.
    assert len(seen) <= (4 if "function" not in shape and shape != "readonly" else 4 * 30)
    if result.success:
        out = result.data
        for _ in range(30):
            assert out.kind == "b"
            out = child_of(out)
        assert out == 1
    else:
        assert len(str(result.error)) < 500_000


@pytest.mark.parametrize("shape", UNIONS)
@pytest.mark.parametrize("ok", [True, False])
async def test_a_recursive_union_does_not_validate_a_value_for_each_way_to_it_async(shape, ok):
    seen = []

    async def check(value):
        seen.append(value)
        if len(seen) > 1000:
            raise ExplodedError
        return ok

    Tree = UNIONS[shape](z.int().refine(check, "bad leaf"))
    result = await Tree.safeParseAsync(nested(12, row, 1))
    assert result.success is ok
    assert len(seen) <= 4 * 12
    if result.success:
        out = result.data
        for _ in range(12):
            out = child_of(out)
        assert out == 1


def test_arrays_and_records_between_the_unions():
    for between, wrap in (
        (z.array, lambda child: [child, child]),
        (lambda s: z.record(z.string(), s), lambda child: {"x": child, "y": 1}),
    ):
        leaf, seen = counted(True)
        A, B = options(z.lazy(lambda b=between: b(Tree)), z.lazy(lambda b=between: b(Tree)))  # noqa: B023
        Tree = z.union([A, B, leaf])
        value = nested(8, lambda child, w=wrap: {"kind": "b", "child": w(child)}, 1)
        assert Tree.safeParse(value).success
        assert len(seen) <= 1000


def test_the_same_object_in_two_places_gives_two_results():
    A, B = options(z.lazy(lambda: Pair), z.lazy(lambda: Pair))

    class Pair(z.Object):
        left = z.lazy(lambda: Tree)
        right = z.lazy(lambda: Tree)

    Tree = z.union([A, B, z.record(z.string(), z.int())])
    shared = {"n": 1}
    pair = child_of(Tree.parse({"kind": "b", "child": {"left": shared, "right": shared}}))
    assert pair.left == pair.right == {"n": 1}
    assert pair.left is not pair.right

    shared = {"n": "x"}
    result = Tree.safeParse({"kind": "b", "child": {"left": shared, "right": shared}})
    failed = {tuple(i["path"]) for i in result.error.issues[0]["errors"][1]}
    assert failed == {("child", "left"), ("child", "right")}
    for issue in result.error.issues[0]["errors"][1]:
        assert issue["errors"][2][0]["path"] == [*issue["path"], "n"]


def test_an_option_can_pipe_what_another_one_reads():
    """A pipe ends at any issue of its first side. The same issue does not end the other option."""
    Names = z.lazy(lambda: Union)
    Union = z.union([z.array(Names).min(2), z.string()])

    class A(z.Object):
        names = Names.pipe(z.any())

    class B(z.Object):
        names = Names

    result = z.union([A, B]).safeParse({"names": ["x"]})
    assert [i["code"] for i in result.error.issues] == ["too_small"]


Tree = z.union([z.record(z.string(), z.lazy(lambda: Tree)), z.int()])


def change(node):
    """What a function should not do, but can: change the value it gets, and the values inside."""
    if isinstance(node, dict):
        for child in [*node.values()]:
            change(child)
        node["x"] = "changed"
    return node


IN_PLACE = {
    "transform": lambda: z.lazy(lambda: Tree).transform(change),
    "refine": lambda: Tree.refine(change),
    "superRefine": lambda: Tree.superRefine(lambda value, ctx: change(value) and None),
    "overwrite": lambda: Tree.overwrite(change),
    "codec": lambda: z.codec(z.lazy(lambda: Tree), z.any(), decode=change, encode=change),
    "custom": lambda: z.lazy(lambda: Tree).pipe(z.custom(change)),
}


@pytest.mark.parametrize("how", IN_PLACE)
@pytest.mark.parametrize("make", [z.union, z.xor])
@pytest.mark.parametrize("first", [True, False])
async def test_a_function_only_changes_the_value_of_its_own_option(how, make, first):
    class Changes(z.Object):
        child = IN_PLACE[how]()
        kind = z.literal("no")

    class Keeps(z.Object):
        child = z.lazy(lambda: Tree)

    schema = make([Changes, Keeps] if first else [Keeps, Changes])
    value = {"child": {"a": {"b": 1}, "c": 2}}
    assert schema.parse(value).child == value["child"]
    assert (await schema.parseAsync(value)).child == value["child"]


async def test_an_async_function_only_changes_the_value_of_its_own_option():
    async def change_later(node):
        return change(node)

    class Changes(z.Object):
        child = z.lazy(lambda: Tree).transform(change_later)
        kind = z.literal("no")

    class Keeps(z.Object):
        child = z.lazy(lambda: Tree)

    for options in ([Changes, Keeps], [Keeps, Changes]):
        out = await z.union(options).parseAsync({"child": {"a": {"b": 1}}})
        assert out.child == {"a": {"b": 1}}


async def test_a_function_that_runs_later_only_changes_the_value_of_its_own_option():
    async def later(value):
        return value

    class Waits(z.Object):
        tree = z.lazy(lambda: Tree)
        name = z.string().transform(later)

    class Changes(z.Object):
        # Runs when the name is there. By then the other option has read the tree, too.
        child = z.lazy(lambda: Waits).transform(lambda waits: change(waits.tree))
        kind = z.literal("no")

    class Reads(z.Object):
        tree = z.lazy(lambda: Tree)

    class Keeps(z.Object):
        child = Reads

    for options in ([Changes, Keeps], [Keeps, Changes]):
        out = await z.union(options).parseAsync({"child": {"tree": {"a": {"b": 1}}, "name": "x"}})
        assert child_of(out).tree == {"a": {"b": 1}}


def test_readonly_only_freezes_the_value_of_its_own_option():
    class Node(z.Object):
        name = z.string()
        child = z.lazy(lambda: Node).nullable()

    Either = z.union([Node, z.string()])

    class Frozen(z.Object):
        node = Either.readonly()
        kind = z.literal("no")

    class Open(z.Object):
        node = Either

    node = z.union([Frozen, Open]).parse({"node": {"name": "a", "child": None}}).node
    assert isinstance(node, Node)
    node.name = "b"
    assert node.name == "b"


# Each one runs Tree on another value than the one that is in the input at the same place.
MADE = {
    "preprocess": (z.preprocess(lambda value: {"made": 1}, Tree), {"made": 1}),
    "codec": (z.codec(z.any(), Tree, decode=lambda v: {"made": 1}, encode=lambda v: v), {"made": 1}),
    "pipe": (z.any().transform(lambda value: {"made": 1}).pipe(Tree), {"made": 1}),
}


@pytest.mark.parametrize("how", MADE)
def test_a_value_that_was_made_is_not_the_one_in_the_input(how):
    Makes, made = MADE[how]

    class Made(z.Object):
        child = Makes

    class Given(z.Object):
        child = Tree

    class NotMade(Made):
        kind = z.literal("no")

    class NotGiven(Given):
        kind = z.literal("no")

    value = {"child": {"given": 1}}
    assert z.union([NotMade, Given]).parse(value).child == {"given": 1}
    assert z.union([NotGiven, Made]).parse(value).child == made


def test_defaults_that_are_validated_are_apart():
    class First(z.Object):
        child = Tree.prefault({"first": 1})
        kind = z.literal("no")

    class Second(z.Object):
        child = Tree.prefault({"second": 1})

    assert z.union([First, Second]).parse({}).child == {"second": 1}


def test_the_keys_and_items_of_one_container_are_apart():
    Key = z.union([z.tuple((z.lazy(lambda: Key), z.lazy(lambda: Key))), z.int()])

    class Holder(z.Object):
        items = z.set(Key)
        record = z.record(Key, z.int())
        map = z.map(Key, Key)

    value = {
        "items": {(1, 2), (3, 4), (5, (6, 7))},
        "record": {(1, 2): 1, (3, 4): 2},
        "map": {(1, 2): (3, 4), (5, 6): (7, 8)},
    }
    out = z.union([z.string(), Holder]).parse(value)
    assert isinstance(out, Holder)
    assert {"items": out.items, "record": out.record, "map": out.map} == value


def test_keys_with_the_same_hash_are_apart():
    assert hash(-1) == hash(-2)
    Records = z.union([z.record(z.int(), z.lazy(lambda: Records)), z.string()])
    Maps = z.union([z.map(z.int(), z.lazy(lambda: Maps)), z.string()])
    for schema in (Records, Maps):
        value = {-1: {1: "a"}, -2: {1: "b"}}
        assert schema.parse(value) == value
        assert not schema.safeParse({-1: {1: "a"}, -2: {1: 5}}).success


def test_equal_keys_of_two_mappings_are_the_same_place():
    leaf, seen = counted(True)
    Tree = z.union(
        [
            z.record(z.string(), z.lazy(lambda: Tree)).refine(lambda value: False),
            z.map(z.string(), z.lazy(lambda: Tree)),
            leaf,
        ]
    )

    class Name(str):
        """Equal to the plain string, but another object each time."""

    value = nested(12, lambda child: {Name("key"): child}, 1)
    assert Tree.safeParse(value).success
    assert len(seen) <= 4 * 12


def test_a_check_validates_the_output():
    Lower = z.string().regex(r"^[a-z]+$").toUpperCase()
    Names = z.union([z.record(z.string(), z.lazy(lambda: Names)), Lower])

    class Node(z.Object):
        names = Names

    value = {"names": {"a": "b"}}
    out = z.union([Node, z.int()]).parse(value)
    assert isinstance(out, Node)
    assert out.names == {"a": "B"}
    # "B" is not what Names takes.
    checked = z.lazy(lambda: Node).pipe(z.any()).check(z.property("names", Names))
    assert not z.union([checked, z.int()]).safeParse(value).success

    class First(z.Object):
        names = Names
        kind = z.literal("no")

    class Second(z.Object):
        names = Names.check(Names)

    assert not z.union([First, Second]).safeParse(value).success


def test_options_after_the_one_that_takes_the_value_do_not_run():
    def fail(value):
        raise AssertionError("not reached")

    assert z.union([z.int(), z.any().transform(fail)]).parse(1) == 1


# --------------------------------------------------------------------------- #
# The errors of recursive unions
# --------------------------------------------------------------------------- #


def tree_of(result):
    """Every issue of a failed parse, the ones inside failed unions too."""
    found, stack = [], [result.error.issues]
    while stack:
        for issue in stack.pop():
            found.append(issue)
            stack.extend(issue.get("errors") or [])
    return found


def test_a_small_error_lists_the_failure_under_each_option():
    Tree = of(z.union)(z.number())
    result = Tree.safeParse({"kind": "b", "child": {"kind": "b", "child": "x"}})

    def expected(path, wrong_kind, child):
        kind = {"code": "invalid_value", "path": [*path, "kind"], "values": ["a"]}
        kind["message"] = 'Invalid input: expected "a"'
        number = {"code": "invalid_type", "expected": "number", "path": path}
        number["message"] = f"Invalid input: expected number, received {wrong_kind}"
        errors = [[kind, child], [child], [number]] if child else None
        return {"code": "invalid_union", "path": path, "errors": errors, "message": "Invalid input"}

    def not_an_object(path):
        message = "Invalid input: expected object, received string"
        return [{"code": "invalid_type", "expected": "object", "path": path, "message": message}]

    leaf_path = ["child", "child"]
    leaf = expected(leaf_path, "string", None)
    message = "Invalid input: expected number, received string"
    number = [{"code": "invalid_type", "expected": "number", "path": leaf_path, "message": message}]
    leaf["errors"] = [not_an_object(leaf_path), not_an_object(leaf_path), number]
    assert result.error.issues == [expected([], "object", expected(["child"], "object", leaf))]


def test_a_large_error_lists_each_failure_once():
    Tree = of(z.union)(z.number())
    result = Tree.safeParse(nested(20, lambda child: {"kind": "b", "child": child}, "x"))
    issues = tree_of(result)
    assert len(issues) < 200  # with every failure under every option, about 4 million
    unions = [i for i in issues if i["code"] == "invalid_union"]
    listed = [tuple(i["path"]) for i in unions if i["errors"]]
    assert listed[:21] == [("child",) * level for level in range(21)]  # down to the leaf
    assert set(listed[21:]) <= {("child",) * 20}  # which is no container: both options ran on it
    left_out = [i for i in unions if not i["errors"]]
    assert left_out
    assert {i["note"] for i in left_out} == {"Nested errors left out"}
    assert {i["message"] for i in unions} == {"Invalid input"}
    assert len(json.dumps(result.error.issues)) < 100_000
    assert "Invalid input" in z.prettifyError(result.error)
    assert z.treeifyError(result.error)["properties"]["child"]


def test_the_error_of_a_very_deep_value_stops_somewhere(engine):
    depth = 60 if engine == "python" else 180
    Json = z.union([z.string(), z.number(), z.array(z.lazy(lambda: Json))])
    result = Json.safeParse(nested(depth, lambda child: [child], None))
    assert len(tree_of(result)) < 200
    assert len(str(result.error)) < 500_000


def test_every_wrong_item_of_a_list_keeps_its_errors():
    """The limit is for one failed union, not for the list around it."""
    result = z.array(z.union([z.string(), z.int()])).safeParse([None] * 500)
    assert [len(i["errors"]) for i in result.error.issues] == [2] * 500


def test_functions_get_errors_of_a_limited_size():
    sizes = []

    def size(issue):
        sizes.append(len(json.dumps(issue.get("errors"), default=str)))

    def caught(ctx):
        sizes.append(len(str(ctx.error)))
        return "caught"

    value = nested(20, lambda child: {"kind": "b", "child": child}, "x")
    result = of(lambda members: z.union(members, error=size))(z.number()).safeParse(value)
    assert result.error.issues
    assert sizes
    assert of(z.union)(z.number()).catch(caught).parse(value) == "caught"
    assert max(sizes) < 300_000  # all of it would be more than 100 MB


def test_an_error_function_is_not_asked_about_errors_that_are_left_out():
    asked = []

    def message(issue):
        asked.append(len(issue["errors"]))
        return f"none of {len(issue['errors'])}"

    Tree = of(lambda members: z.union(members, error=message))(z.number())
    result = Tree.safeParse(nested(20, lambda child: {"kind": "b", "child": child}, "x"))
    assert result.error.issues[0]["message"] == "none of 3"
    assert set(asked) == {3}


# -- checks of a lazy schema ------------------------------------------------------------------- #
class LazyNode(z.Object):
    value = z.number()
    child = z.lazy(lambda: LazyNode).refine(lambda n: n.value > 0, "positive").nullable()


def test_the_checks_of_a_lazy_schema_run(engine):
    odd = z.lazy(lambda: z.number()).refine(lambda v: v % 2 == 1, "odd")

    class Holder(z.Object):
        items = z.array(odd)

    assert [odd.safeParse(v).success for v in (1, 2, "x")] == [True, False, False]
    assert [i["path"] for i in Holder.safeParse({"items": [1, 2, 4]}).error.issues] == [
        ["items", 1],
        ["items", 2],
    ]
    assert not odd.safeEncode(2).success
    refused = z.lazy(lambda: z.string()).superRefine(lambda v, ctx: ctx.addIssue(f"not {v}"))
    assert refused.safeParse("a").error.issues[0]["message"] == "not a"
    assert z.lazy(lambda: z.string()).overwrite(str.upper).parse("a") == "A"


def test_the_checks_of_a_lazy_schema_that_contains_itself_run_at_every_level(engine):
    result = LazyNode.safeParse({"value": 0, "child": {"value": 1, "child": {"value": 0, "child": None}}})
    assert [(i["path"], i["message"]) for i in result.error.issues] == [(["child", "child"], "positive")]
