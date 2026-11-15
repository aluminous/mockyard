"""AST node types produced by :mod:`.parser` (mirrors Spring's ``spel.ast`` classes)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


class Node:
    __slots__ = ("start", "end")

    def __init__(self, start: int, end: int) -> None:
        self.start = start
        self.end = end

    def children(self) -> Iterator[Node]:
        return iter(())

    def __repr__(self) -> str:
        fields = ", ".join(
            f"{k}={getattr(self, k)!r}"
            for cls in type(self).__mro__
            for k in getattr(cls, "__slots__", ())
            if k not in ("start", "end")
        )
        return f"{type(self).__name__}({fields})"


class Lit(Node):
    """Int, Long, Double, Float, String or Boolean literal."""

    __slots__ = ("value",)

    def __init__(self, start: int, end: int, value: Any) -> None:
        super().__init__(start, end)
        self.value = value


class NullLit(Node):
    __slots__ = ()


class PropRef(Node):
    __slots__ = ("name", "null_safe")

    def __init__(self, start: int, end: int, name: str, null_safe: bool) -> None:
        super().__init__(start, end)
        self.name = name
        self.null_safe = null_safe


class MethodRef(Node):
    __slots__ = ("name", "null_safe", "args")

    def __init__(self, start: int, end: int, name: str, null_safe: bool, args: list[Node]) -> None:
        super().__init__(start, end)
        self.name = name
        self.null_safe = null_safe
        self.args = args

    def children(self) -> Iterator[Node]:
        return iter(self.args)


class FuncRef(Node):
    __slots__ = ("name", "args")

    def __init__(self, start: int, end: int, name: str, args: list[Node]) -> None:
        super().__init__(start, end)
        self.name = name
        self.args = args

    def children(self) -> Iterator[Node]:
        return iter(self.args)


class VarRef(Node):
    __slots__ = ("name",)

    def __init__(self, start: int, end: int, name: str) -> None:
        super().__init__(start, end)
        self.name = name


class Compound(Node):
    __slots__ = ("nodes",)

    def __init__(self, start: int, end: int, nodes: list[Node]) -> None:
        super().__init__(start, end)
        self.nodes = nodes

    def children(self) -> Iterator[Node]:
        return iter(self.nodes)


class Indexer(Node):
    __slots__ = ("index",)

    def __init__(self, start: int, end: int, index: Node) -> None:
        super().__init__(start, end)
        self.index = index

    def children(self) -> Iterator[Node]:
        yield self.index


class Selection(Node):
    __slots__ = ("variant", "null_safe", "expr")

    def __init__(self, start: int, end: int, variant: str, null_safe: bool, expr: Node) -> None:
        super().__init__(start, end)
        self.variant = variant
        self.null_safe = null_safe
        self.expr = expr

    def children(self) -> Iterator[Node]:
        yield self.expr


class Projection(Node):
    __slots__ = ("null_safe", "expr")

    def __init__(self, start: int, end: int, null_safe: bool, expr: Node) -> None:
        super().__init__(start, end)
        self.null_safe = null_safe
        self.expr = expr

    def children(self) -> Iterator[Node]:
        yield self.expr


def _is_constant(node: Node) -> bool:
    if isinstance(node, Lit):
        return True
    if isinstance(node, InlineList | InlineMap):
        return node.constant
    return False


class InlineList(Node):
    __slots__ = ("items", "constant")

    def __init__(self, start: int, end: int, items: list[Node]) -> None:
        super().__init__(start, end)
        self.items = items
        # InlineList.checkIfConstant: literals and constant inline lists only.
        self.constant = all(
            isinstance(i, Lit) or (isinstance(i, InlineList) and i.constant) for i in items
        )

    def children(self) -> Iterator[Node]:
        return iter(self.items)


class InlineMap(Node):
    __slots__ = ("pairs", "constant")

    def __init__(self, start: int, end: int, pairs: list[tuple[Node, Node]]) -> None:
        super().__init__(start, end)
        self.pairs = pairs
        # InlineMap.checkIfConstant: keys literal or bare identifier, values constant.
        self.constant = all(
            (isinstance(k, Lit) or isinstance(k, PropRef)) and _is_constant(v) for k, v in pairs
        )

    def children(self) -> Iterator[Node]:
        for k, v in self.pairs:
            yield k
            yield v


class TypeRef(Node):
    __slots__ = ("name", "dims")

    def __init__(self, start: int, end: int, name: str, dims: int) -> None:
        super().__init__(start, end)
        self.name = name
        self.dims = dims


class Ctor(Node):
    __slots__ = ("name", "args", "array_dims", "array_init")

    def __init__(
        self,
        start: int,
        end: int,
        name: str,
        args: list[Node],
        array_dims: list[Node | None] | None = None,
        array_init: Node | None = None,
    ) -> None:
        super().__init__(start, end)
        self.name = name
        self.args = args
        self.array_dims = array_dims
        self.array_init = array_init

    def children(self) -> Iterator[Node]:
        yield from self.args
        for d in self.array_dims or ():
            if d is not None:
                yield d
        if self.array_init is not None:
            yield self.array_init


class BeanRef(Node):
    __slots__ = ("name",)

    def __init__(self, start: int, end: int, name: str) -> None:
        super().__init__(start, end)
        self.name = name


class BinOp(Node):
    __slots__ = ("op", "left", "right")

    def __init__(self, start: int, end: int, op: str, left: Node, right: Node) -> None:
        super().__init__(start, end)
        self.op = op
        self.left = left
        self.right = right

    def children(self) -> Iterator[Node]:
        yield self.left
        yield self.right


class Unary(Node):
    __slots__ = ("op", "operand")

    def __init__(self, start: int, end: int, op: str, operand: Node) -> None:
        super().__init__(start, end)
        self.op = op
        self.operand = operand

    def children(self) -> Iterator[Node]:
        yield self.operand


class IncDec(Node):
    __slots__ = ("inc", "postfix", "operand")

    def __init__(self, start: int, end: int, inc: bool, postfix: bool, operand: Node) -> None:
        super().__init__(start, end)
        self.inc = inc
        self.postfix = postfix
        self.operand = operand

    def children(self) -> Iterator[Node]:
        yield self.operand


class Ternary(Node):
    __slots__ = ("cond", "if_true", "if_false")

    def __init__(self, start: int, end: int, cond: Node, if_true: Node, if_false: Node) -> None:
        super().__init__(start, end)
        self.cond = cond
        self.if_true = if_true
        self.if_false = if_false

    def children(self) -> Iterator[Node]:
        yield self.cond
        yield self.if_true
        yield self.if_false


class Elvis(Node):
    __slots__ = ("value", "fallback")

    def __init__(self, start: int, end: int, value: Node, fallback: Node) -> None:
        super().__init__(start, end)
        self.value = value
        self.fallback = fallback

    def children(self) -> Iterator[Node]:
        yield self.value
        yield self.fallback


class Assign(Node):
    __slots__ = ("target", "value")

    def __init__(self, start: int, end: int, target: Node, value: Node) -> None:
        super().__init__(start, end)
        self.target = target
        self.value = value

    def children(self) -> Iterator[Node]:
        yield self.target
        yield self.value


def walk(node: Node) -> Iterator[Node]:
    """All nodes, depth first (iterative: safe for deep trees)."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(list(n.children())))
