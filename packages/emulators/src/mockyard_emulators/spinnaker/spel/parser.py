"""Tokenizer and recursive-descent parser for SpEL expressions (inside ``${...}``).

A port of Spring 5.2.9 ``Tokenizer`` and ``InternalSpelExpressionParser``: same grammar, same
precedence, same error messages and positions. It produces the AST in :mod:`.ast`.

Precedence, lowest first: assignment / Elvis / ternary (right-assoc), ``or``/``||``,
``and``/``&&``, one relational operator (``== != < <= > >= eq ne lt le gt ge instanceof matches
between``, non-associative), ``+ -``, ``* / %`` (also ``div mod``), ``^`` (non-associative),
unary ``- + ! not``, then primary expressions with ``.``/``?.``/``[...]`` chains.
"""

from __future__ import annotations

from dataclasses import dataclass

from mockyard_emulators.spinnaker.spel import ast
from mockyard_emulators.spinnaker.spel.errors import (
    NFE,
    JavaThrowable,
    SpelParseError,
    Unsupported,
    spel_parse_error,
    spel_text,
)
from mockyard_emulators.spinnaker.spel.javatypes import JFloat, JLong

MAX_DEPTH = 64

# TokenKind in declaration order (ordinal matters for the identifier quirk).
_KINDS: list[tuple[str, str]] = [
    ("LITERAL_INT", ""),
    ("LITERAL_LONG", ""),
    ("LITERAL_HEXINT", ""),
    ("LITERAL_HEXLONG", ""),
    ("LITERAL_STRING", ""),
    ("LITERAL_REAL", ""),
    ("LITERAL_REAL_FLOAT", ""),
    ("LPAREN", "("),
    ("RPAREN", ")"),
    ("COMMA", ","),
    ("IDENTIFIER", ""),
    ("COLON", ":"),
    ("HASH", "#"),
    ("RSQUARE", "]"),
    ("LSQUARE", "["),
    ("LCURLY", "{"),
    ("RCURLY", "}"),
    ("DOT", "."),
    ("PLUS", "+"),
    ("STAR", "*"),
    ("MINUS", "-"),
    ("SELECT_FIRST", "^["),
    ("SELECT_LAST", "$["),
    ("QMARK", "?"),
    ("PROJECT", "!["),
    ("DIV", "/"),
    ("GE", ">="),
    ("GT", ">"),
    ("LE", "<="),
    ("LT", "<"),
    ("EQ", "=="),
    ("NE", "!="),
    ("MOD", "%"),
    ("NOT", "!"),
    ("ASSIGN", "="),
    ("INSTANCEOF", "instanceof"),
    ("MATCHES", "matches"),
    ("BETWEEN", "between"),
    ("SELECT", "?["),
    ("POWER", "^"),
    ("ELVIS", "?:"),
    ("SAFE_NAVI", "?."),
    ("BEAN_REF", "@"),
    ("FACTORY_BEAN_REF", "&"),
    ("SYMBOLIC_OR", "||"),
    ("SYMBOLIC_AND", "&&"),
    ("INC", "++"),
    ("DEC", "--"),
]
CHARS = dict(_KINDS)
ORDINAL = {k: i for i, (k, _) in enumerate(_KINDS)}
_ALT_OPS = {"DIV", "EQ", "GE", "GT", "LE", "LT", "MOD", "NE", "NOT"}
_RELATIONAL = {"GT", "GE", "LT", "LE", "EQ", "NE"}


def kind_text(kind: str) -> str:
    """``TokenKind.toString()`` lower-cased, as parse messages print it."""
    chars = CHARS[kind]
    return (kind + (f"({chars})" if chars else "")).lower()


@dataclass(slots=True)
class Token:
    kind: str
    data: str | None
    start: int
    end: int

    def text(self) -> str:
        return self.data if self.data is not None else CHARS[self.kind]


def _is_alpha(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _is_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_hex(ch: str) -> bool:
    return _is_digit(ch) or ("a" <= ch <= "f") or ("A" <= ch <= "F")


class Tokenizer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.chars = text + "\0"
        self.max = len(self.chars)
        self.pos = 0
        self.tokens: list[Token] = []

    def _err(self, start: int, name: str, *inserts: object) -> SpelParseError:
        return spel_parse_error(self.text, start, name, *inserts)

    def process(self) -> list[Token]:
        c = self.chars
        while self.pos < self.max:
            ch = c[self.pos]
            if _is_alpha(ch) or ch == "_":
                self._identifier()
                continue
            two = c[self.pos : self.pos + 2]
            if ch == "+":
                self._push2("INC") if two == "++" else self._push1("PLUS")
            elif ch == "-":
                self._push2("DEC") if two == "--" else self._push1("MINUS")
            elif ch in ":.,*/%()[#]{}@":
                self._push1(
                    {
                        ":": "COLON",
                        ".": "DOT",
                        ",": "COMMA",
                        "*": "STAR",
                        "/": "DIV",
                        "%": "MOD",
                        "(": "LPAREN",
                        ")": "RPAREN",
                        "[": "LSQUARE",
                        "#": "HASH",
                        "]": "RSQUARE",
                        "{": "LCURLY",
                        "}": "RCURLY",
                        "@": "BEAN_REF",
                    }[ch]
                )
            elif ch == "^":
                self._push2("SELECT_FIRST") if two == "^[" else self._push1("POWER")
            elif ch == "!":
                if two == "!=":
                    self._push2("NE")
                elif two == "![":
                    self._push2("PROJECT")
                else:
                    self._push1("NOT")
            elif ch == "=":
                self._push2("EQ") if two == "==" else self._push1("ASSIGN")
            elif ch == "&":
                self._push2("SYMBOLIC_AND") if two == "&&" else self._push1("FACTORY_BEAN_REF")
            elif ch == "|":
                if two != "||":
                    raise self._err(self.pos, "MISSING_CHARACTER", "|")
                self._push2("SYMBOLIC_OR")
            elif ch == "?":
                if two == "?[":
                    self._push2("SELECT")
                elif two == "?:":
                    self._push2("ELVIS")
                elif two == "?.":
                    self._push2("SAFE_NAVI")
                else:
                    self._push1("QMARK")
            elif ch == "$":
                self._push2("SELECT_LAST") if two == "$[" else self._identifier()
            elif ch == ">":
                self._push2("GE") if two == ">=" else self._push1("GT")
            elif ch == "<":
                self._push2("LE") if two == "<=" else self._push1("LT")
            elif _is_digit(ch):
                self._number(ch == "0")
            elif ch in " \t\r\n":
                self.pos += 1
            elif ch == "'" or ch == '"':
                self._quoted(ch)
            elif ch == "\0":
                self.pos += 1
            elif ch == "\\":
                raise self._err(self.pos, "UNEXPECTED_ESCAPE_CHAR")
            else:
                raise JavaThrowable(
                    "java.lang.IllegalStateException", f"Cannot handle ({ord(ch)}) '{ch}'"
                )
        return self.tokens

    def _push1(self, kind: str) -> None:
        self.tokens.append(Token(kind, None, self.pos, self.pos + 1))
        self.pos += 1

    def _push2(self, kind: str) -> None:
        self.tokens.append(Token(kind, None, self.pos, self.pos + 2))
        self.pos += 2

    def _quoted(self, quote: str) -> None:
        start = self.pos
        c = self.chars
        while True:
            self.pos += 1
            ch = c[self.pos]
            terminated = False
            if ch == quote:
                if c[self.pos + 1] == quote:
                    self.pos += 1
                else:
                    terminated = True
            if self.pos == self.max - 1:
                name = (
                    "NON_TERMINATING_QUOTED_STRING"
                    if quote == "'"
                    else ("NON_TERMINATING_DOUBLE_QUOTED_STRING")
                )
                raise self._err(start, name)
            if terminated:
                break
        self.pos += 1
        self.tokens.append(Token("LITERAL_STRING", c[start : self.pos], start, self.pos))

    def _number(self, first_zero: bool) -> None:
        c = self.chars
        start = self.pos
        is_real = False
        if first_zero and c[self.pos + 1] in "xX":
            self.pos += 1
            while True:
                self.pos += 1
                if not _is_hex(c[self.pos]):
                    break
            data = c[start + 2 : self.pos]
            is_long = c[self.pos] in "Ll"
            if not data:
                end = self.pos
                if is_long:
                    raise self._err(start, "NOT_A_LONG", self.text[start : end + 1])
                raise self._err(start, "NOT_AN_INTEGER", self.text[start:end])
            self.tokens.append(
                Token("LITERAL_HEXLONG" if is_long else "LITERAL_HEXINT", data, start, self.pos)
            )
            if is_long:
                self.pos += 1
            return
        while True:
            self.pos += 1
            if not _is_digit(c[self.pos]):
                break
        if c[self.pos] == ".":
            is_real = True
            dot = self.pos
            while True:
                self.pos += 1
                if not _is_digit(c[self.pos]):
                    break
            if self.pos == dot + 1:
                self.pos = dot
                self.tokens.append(Token("LITERAL_INT", c[start:dot], start, dot))
                return
        end = self.pos
        ch = c[self.pos]
        if ch in "Ll":
            if is_real:
                raise self._err(start, "REAL_CANNOT_BE_LONG")
            self.tokens.append(Token("LITERAL_LONG", c[start:end], start, end))
            self.pos += 1
        elif ch in "eE":
            self.pos += 1
            if c[self.pos] in "+-":
                self.pos += 1
            while True:
                self.pos += 1
                if not _is_digit(c[self.pos]):
                    break
            is_float = False
            if c[self.pos] in "fF":
                is_float = True
                self.pos += 1
            elif c[self.pos] in "dD":
                self.pos += 1
            kind = "LITERAL_REAL_FLOAT" if is_float else "LITERAL_REAL"
            self.tokens.append(Token(kind, c[start : self.pos], start, self.pos))
        else:
            is_float = False
            if ch in "fF":
                is_real = is_float = True
                self.pos += 1
                end = self.pos
            elif ch in "dD":
                is_real = True
                self.pos += 1
                end = self.pos
            if is_real:
                kind = "LITERAL_REAL_FLOAT" if is_float else "LITERAL_REAL"
                self.tokens.append(Token(kind, c[start:end], start, end))
            else:
                self.tokens.append(Token("LITERAL_INT", c[start:end], start, end))

    def _identifier(self) -> None:
        c = self.chars
        start = self.pos
        while True:
            self.pos += 1
            ch = c[self.pos]
            if not (_is_alpha(ch) or _is_digit(ch) or ch == "_" or ch == "$"):
                break
        word = c[start : self.pos]
        if len(word) in (2, 3) and word.upper() in _ALT_OPS:
            kind = word.upper()
            self.tokens.append(Token(kind, word, start, start + len(CHARS[kind])))
            return
        self.tokens.append(Token("IDENTIFIER", word, start, self.pos))


def _illegal_state(msg: str) -> JavaThrowable:
    return JavaThrowable("java.lang.IllegalStateException", msg)


class Parser:
    """Parses one expression (the text between ``${`` and ``}``, already trimmed)."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = Tokenizer(text).process()
        self.i = 0
        self.depth = 0

    # -- token helpers
    def _peek(self) -> Token | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _peek_kind(self, *kinds: str) -> bool:
        t = self._peek()
        return t is not None and t.kind in kinds

    def _peek_identifier_like(self) -> bool:
        """``peekToken(IDENTIFIER)``: also true for operator words (``div``, ``eq``, ...)."""
        t = self._peek()
        if t is None:
            return False
        if t.kind == "IDENTIFIER":
            return True
        return ORDINAL["DIV"] <= ORDINAL[t.kind] <= ORDINAL["NOT"] and t.data is not None

    def _peek_word(self, word: str) -> bool:
        t = self._peek()
        return t is not None and t.kind == "IDENTIFIER" and (t.data or "").lower() == word

    def _take(self) -> Token:
        if self.i >= len(self.tokens):
            raise _illegal_state("No token")
        t = self.tokens[self.i]
        self.i += 1
        return t

    def _next(self) -> Token | None:
        t = self._peek()
        if t is not None:
            self.i += 1
        return t

    def _consume_if(self, kind: str) -> bool:
        if self._peek_kind(kind):
            self.i += 1
            return True
        return False

    def _err(self, pos: int, name: str, *inserts: object) -> SpelParseError:
        return spel_parse_error(self.text, pos, name, *inserts)

    def _eat(self, kind: str) -> Token:
        t = self._next()
        if t is None:
            raise self._err(len(self.text), "OOD")
        if t.kind != kind:
            raise self._err(t.start, "NOT_EXPECTED_TOKEN", kind_text(kind), kind_text(t.kind))
        return t

    @staticmethod
    def _tok_str(t: Token | None) -> str:
        if t is None:
            return ""
        if CHARS[t.kind] == "":
            return t.data or ""
        return kind_text(t.kind)

    # -- entry
    def parse(self) -> ast.Node:
        node = self._expression()
        if node is None:
            raise _illegal_state("No node")
        t = self._peek()
        if t is not None:
            self._next()
            raise self._err(t.start, "MORE_INPUT", self._tok_str(t))
        return node

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise Unsupported(f"expression nested deeper than {MAX_DEPTH} levels")

    def _expression(self) -> ast.Node | None:
        self._enter()
        try:
            return self._expression_inner()
        finally:
            self.depth -= 1

    def _expression_inner(self) -> ast.Node | None:
        expr = self._or()
        t = self._peek()
        if t is None:
            return expr
        if t.kind == "ASSIGN":
            if expr is None:
                expr = ast.NullLit(t.start - 1, t.end - 1)
            self._next()
            value = self._or()
            if value is None:
                raise _illegal_state("No node")
            return ast.Assign(t.start, t.end, expr, value)
        if t.kind == "ELVIS":
            if expr is None:
                expr = ast.NullLit(t.start - 1, t.end - 2)
            self._next()
            other = self._expression()
            if other is None:
                other = ast.NullLit(t.start + 1, t.end + 1)
            return ast.Elvis(t.start, t.end, expr, other)
        if t.kind == "QMARK":
            if expr is None:
                expr = ast.NullLit(t.start - 1, t.end - 1)
            self._next()
            if_true = self._expression()
            self._eat("COLON")
            if_false = self._expression()
            if if_true is None or if_false is None:
                raise _illegal_state("No node")
            return ast.Ternary(t.start, t.end, expr, if_true, if_false)
        return expr

    def _check(self, t: Token, left: ast.Node | None, right: ast.Node | None) -> None:
        if left is None:
            raise self._err(t.start, "LEFT_OPERAND_PROBLEM")
        if right is None:
            raise self._err(t.start, "RIGHT_OPERAND_PROBLEM")

    def _or(self) -> ast.Node | None:
        expr = self._and()
        while self._peek_word("or") or self._peek_kind("SYMBOLIC_OR"):
            t = self._take()
            right = self._and()
            self._check(t, expr, right)
            expr = ast.BinOp(t.start, t.end, "or", expr, right)  # type: ignore[arg-type]
        return expr

    def _and(self) -> ast.Node | None:
        expr = self._relational()
        while self._peek_word("and") or self._peek_kind("SYMBOLIC_AND"):
            t = self._take()
            right = self._relational()
            self._check(t, expr, right)
            expr = ast.BinOp(t.start, t.end, "and", expr, right)  # type: ignore[arg-type]
        return expr

    def _relational(self) -> ast.Node | None:
        expr = self._sum()
        t = self._peek()
        if t is None:
            return expr
        op: str | None = None
        if t.kind in _RELATIONAL:
            op = {"GT": ">", "GE": ">=", "LT": "<", "LE": "<=", "EQ": "==", "NE": "!="}[t.kind]
        elif t.kind == "IDENTIFIER" and (t.data or "").lower() in (
            "instanceof",
            "matches",
            "between",
        ):
            op = (t.data or "").lower()
        if op is None:
            return expr
        self._take()
        right = self._sum()
        self._check(t, expr, right)
        return ast.BinOp(t.start, t.end, op, expr, right)  # type: ignore[arg-type]

    def _sum(self) -> ast.Node | None:
        expr = self._product()
        while self._peek_kind("PLUS", "MINUS", "INC"):
            t = self._take()
            right = self._product()
            if right is None:
                raise self._err(t.start, "RIGHT_OPERAND_PROBLEM")
            if t.kind == "INC":
                continue  # Spring drops the operand here as well
            expr = ast.BinOp(t.start, t.end, "+" if t.kind == "PLUS" else "-", expr, right)  # type: ignore[arg-type]
        return expr

    def _product(self) -> ast.Node | None:
        expr = self._power()
        while self._peek_kind("STAR", "DIV", "MOD"):
            t = self._take()
            right = self._power()
            self._check(t, expr, right)
            op = {"STAR": "*", "DIV": "/", "MOD": "%"}[t.kind]
            expr = ast.BinOp(t.start, t.end, op, expr, right)  # type: ignore[arg-type]
        return expr

    def _power(self) -> ast.Node | None:
        expr = self._unary()
        if self._peek_kind("POWER"):
            t = self._take()
            right = self._unary()
            if right is None:
                raise self._err(t.start, "RIGHT_OPERAND_PROBLEM")
            if expr is None:
                raise _illegal_state("No node")
            return ast.BinOp(t.start, t.end, "^", expr, right)
        if expr is not None and self._peek_kind("INC", "DEC"):
            t = self._take()
            return ast.IncDec(t.start, t.end, t.kind == "INC", True, expr)
        return expr

    def _unary(self) -> ast.Node | None:
        if self._peek_kind("PLUS", "MINUS", "NOT"):
            t = self._take()
            self._enter()
            try:
                operand = self._unary()
            finally:
                self.depth -= 1
            if operand is None:
                raise _illegal_state("No node")
            op = {"PLUS": "+", "MINUS": "-", "NOT": "!"}[t.kind]
            return ast.Unary(t.start, t.end, op, operand)
        if self._peek_kind("INC", "DEC"):
            t = self._take()
            self._enter()
            try:
                operand = self._unary()
            finally:
                self.depth -= 1
            if operand is None:
                raise _illegal_state("No node")
            return ast.IncDec(t.start, t.end, t.kind == "INC", False, operand)
        return self._primary()

    def _primary(self) -> ast.Node | None:
        start = self._start_node()
        nodes: list[ast.Node] = []
        node = self._node()
        while node is not None:
            if not nodes and start is not None:
                nodes.append(start)
            nodes.append(node)
            node = self._node()
        if start is None or not nodes:
            return start
        return ast.Compound(start.start, nodes[-1].end, nodes)

    def _node(self) -> ast.Node | None:
        if self._peek_kind("DOT", "SAFE_NAVI"):
            return self._dotted()
        if self._peek_kind("LSQUARE"):
            return self._indexer()
        return None

    def _dotted(self) -> ast.Node:
        t = self._take()
        null_safe = t.kind == "SAFE_NAVI"
        node = (
            self._method_or_property(null_safe)
            or self._function_or_var()
            or self._projection(null_safe)
            or self._selection(null_safe)
        )
        if node is not None:
            return node
        nxt = self._peek()
        if nxt is None:
            raise self._err(t.start, "OOD")
        raise self._err(t.start, "UNEXPECTED_DATA_AFTER_DOT", self._tok_str(nxt))

    def _function_or_var(self) -> ast.Node | None:
        if not self._peek_kind("HASH"):
            return None
        t = self._take()
        name = self._eat("IDENTIFIER")
        args = self._method_args()
        if args is None:
            return ast.VarRef(t.start, name.end, name.data or "")
        return ast.FuncRef(t.start, name.end, name.data or "", args)

    def _method_args(self) -> list[ast.Node] | None:
        if not self._peek_kind("LPAREN"):
            return None
        args: list[ast.Node] = []
        self._arguments(args)
        self._eat("RPAREN")
        return args

    def _arguments(self, acc: list[ast.Node]) -> None:
        t = self._peek()
        if t is None:
            raise _illegal_state("Expected token")
        pos = t.start
        while True:
            self._next()  # '(' first time, ',' after
            t = self._peek()
            if t is None:
                raise self._err(pos, "RUN_OUT_OF_ARGUMENTS")
            if t.kind != "RPAREN":
                arg = self._expression()
                if arg is None:
                    raise _illegal_state("No node")
                acc.append(arg)
            nxt = self._peek()
            if nxt is None or nxt.kind != "COMMA":
                break
        if self._peek() is None:
            raise self._err(pos, "RUN_OUT_OF_ARGUMENTS")

    def _start_node(self) -> ast.Node | None:
        return (
            self._literal()
            or self._paren()
            or self._type_reference()
            or self._null_reference()
            or self._constructor()
            or self._method_or_property(False)
            or self._function_or_var()
            or self._bean_reference()
            or self._projection(False)
            or self._selection(False)
            or self._indexer()
            or self._inline_list_or_map()
        )

    def _paren(self) -> ast.Node | None:
        if not self._peek_kind("LPAREN"):
            return None
        self._next()
        expr = self._expression()
        if expr is None:
            raise _illegal_state("No node")
        self._eat("RPAREN")
        return expr

    def _bean_reference(self) -> ast.Node | None:
        if not self._peek_kind("BEAN_REF", "FACTORY_BEAN_REF"):
            return None
        t = self._take()
        if self._peek_kind("IDENTIFIER"):
            name = self._eat("IDENTIFIER")
            bean = name.data or ""
        elif self._peek_kind("LITERAL_STRING"):
            name = self._eat("LITERAL_STRING")
            bean = (name.data or "")[1:-1]
        else:
            raise self._err(t.start, "INVALID_BEAN_REFERENCE")
        if t.kind == "FACTORY_BEAN_REF":
            bean = "&" + bean
        return ast.BeanRef(t.start, name.end, bean)

    def _type_reference(self) -> ast.Node | None:
        t = self._peek()
        if t is None or not self._peek_identifier_like() or t.data != "T":
            return None
        self._take()
        if self._peek_kind("RSQUARE"):
            return ast.PropRef(t.start, t.end, "T", False)
        self._eat("LPAREN")
        name = self._qualified_id()
        dims = 0
        while self._consume_if("LSQUARE"):
            self._eat("RSQUARE")
            dims += 1
        self._eat("RPAREN")
        return ast.TypeRef(t.start, t.end, name, dims)

    def _null_reference(self) -> ast.Node | None:
        t = self._peek()
        if t is None or not self._peek_identifier_like() or (t.data or "").lower() != "null":
            return None
        self._next()
        return ast.NullLit(t.start, t.end)

    def _projection(self, null_safe: bool) -> ast.Node | None:
        t = self._peek()
        if t is None or not self._consume_if("PROJECT"):
            return None
        expr = self._expression()
        if expr is None:
            raise _illegal_state("No node")
        self._eat("RSQUARE")
        return ast.Projection(t.start, t.end, null_safe, expr)

    def _selection(self, null_safe: bool) -> ast.Node | None:
        t = self._peek()
        if t is None or t.kind not in ("SELECT", "SELECT_FIRST", "SELECT_LAST"):
            return None
        self._next()
        expr = self._expression()
        if expr is None:
            raise self._err(t.start, "MISSING_SELECTION_EXPRESSION")
        self._eat("RSQUARE")
        variant = {"SELECT": "ALL", "SELECT_FIRST": "FIRST", "SELECT_LAST": "LAST"}[t.kind]
        return ast.Selection(t.start, t.end, variant, null_safe, expr)

    def _indexer(self) -> ast.Node | None:
        t = self._peek()
        if t is None or not self._consume_if("LSQUARE"):
            return None
        expr = self._expression()
        if expr is None:
            raise _illegal_state("No node")
        self._eat("RSQUARE")
        return ast.Indexer(t.start, t.end, expr)

    def _inline_list_or_map(self) -> ast.Node | None:
        t = self._peek()
        if t is None or not self._consume_if("LCURLY"):
            return None
        closing = self._peek()
        if self._consume_if("RCURLY"):
            assert closing is not None
            return ast.InlineList(t.start, closing.end, [])
        if self._consume_if("COLON"):
            closing = self._eat("RCURLY")
            return ast.InlineMap(t.start, closing.end, [])
        first = self._expression()
        if first is None:
            raise _illegal_state("No node")
        if self._peek_kind("RCURLY"):
            closing = self._eat("RCURLY")
            return ast.InlineList(t.start, closing.end, [first])
        if self._consume_if("COMMA"):
            items = [first]
            while True:
                item = self._expression()
                if item is None:
                    raise _illegal_state("No node")
                items.append(item)
                if not self._consume_if("COMMA"):
                    break
            closing = self._eat("RCURLY")
            return ast.InlineList(t.start, closing.end, items)
        if self._consume_if("COLON"):
            value = self._expression()
            if value is None:
                raise _illegal_state("No node")
            pairs = [(first, value)]
            while self._consume_if("COMMA"):
                k = self._expression()
                self._eat("COLON")
                v = self._expression()
                if k is None or v is None:
                    raise _illegal_state("No node")
                pairs.append((k, v))
            closing = self._eat("RCURLY")
            return ast.InlineMap(t.start, closing.end, pairs)
        raise self._err(t.start, "OOD")

    def _qualified_id(self) -> str:
        pieces: list[str] = []
        node = self._peek()
        while node is not None and self._valid_qualified_piece(node):
            self._next()
            if node.kind != "DOT":
                pieces.append(node.text())
            node = self._peek()
        if not pieces:
            if node is None:
                raise self._err(len(self.text), "OOD")
            raise self._err(node.start, "NOT_EXPECTED_TOKEN", "qualified ID", kind_text(node.kind))
        return ".".join(pieces)

    @staticmethod
    def _valid_qualified_piece(t: Token) -> bool:
        if t.kind == "LITERAL_STRING":
            return False
        if t.kind in ("DOT", "IDENTIFIER"):
            return True
        value = t.text()
        return bool(value) and all(ch.isalnum() or ch in "_$" for ch in value)

    def _method_or_property(self, null_safe: bool) -> ast.Node | None:
        if not self._peek_identifier_like():
            return None
        t = self._take()
        args = self._method_args()
        name = t.data or ""
        if args is None:
            return ast.PropRef(t.start, t.end, name, null_safe)
        return ast.MethodRef(t.start, t.end, name, null_safe, args)

    def _constructor(self) -> ast.Node | None:
        if not self._peek_word("new"):
            return None
        t = self._take()
        if self._peek_kind("RSQUARE"):
            return ast.PropRef(t.start, t.end, t.data or "new", False)
        name = self._qualified_id()
        if self._peek_kind("LSQUARE"):
            dims: list[ast.Node | None] = []
            while self._consume_if("LSQUARE"):
                if not self._peek_kind("RSQUARE"):
                    dims.append(self._expression())
                else:
                    dims.append(None)
                self._eat("RSQUARE")
            init = self._inline_list_or_map()
            return ast.Ctor(t.start, t.end, name, [], array_dims=dims, array_init=init)
        if not self._peek_kind("LPAREN"):
            pos = self._peek().start if self._peek() is not None else len(self.text)  # type: ignore[union-attr]
            raise self._err(pos, "MISSING_CONSTRUCTOR_ARGS")
        args: list[ast.Node] = []
        self._arguments(args)
        self._eat("RPAREN")
        return ast.Ctor(t.start, t.end, name, args)

    def _literal(self) -> ast.Node | None:
        t = self._peek()
        if t is None:
            return None
        node: ast.Node
        if t.kind in ("LITERAL_INT", "LITERAL_HEXINT"):
            node = _int_literal(t, 16 if t.kind == "LITERAL_HEXINT" else 10, False)
        elif t.kind in ("LITERAL_LONG", "LITERAL_HEXLONG"):
            node = _int_literal(t, 16 if t.kind == "LITERAL_HEXLONG" else 10, True)
        elif t.kind in ("LITERAL_REAL", "LITERAL_REAL_FLOAT"):
            node = _real_literal(t, t.kind == "LITERAL_REAL_FLOAT")
        elif self._peek_word("true") or self._peek_word("false"):
            node = ast.Lit(t.start, t.end, (t.data or "").lower() == "true")
        elif t.kind == "LITERAL_STRING":
            node = ast.Lit(t.start, t.end, _string_value(t.data or ""))
        else:
            return None
        self._next()
        return node


def _string_value(raw: str) -> str:
    q = raw[0]
    return raw[1:-1].replace(q + q, q)


def _int_literal(t: Token, radix: int, is_long: bool) -> ast.Node:
    text = t.data or ""
    try:
        if not text or not all(
            ch in "0123456789abcdefABCDEF"[: 10 if radix == 10 else 22] for ch in text
        ):
            raise ValueError
        value = int(text, radix)
        limit = 2**63 if is_long else 2**31
        if value >= limit:
            raise ValueError
    except ValueError:
        name = "NOT_A_LONG" if is_long else "NOT_AN_INTEGER"
        cause = JavaThrowable(NFE, f'For input string: "{text}"')
        # Literal.getIntLiteral builds the SpelParseException without the expression text.
        err = JavaThrowable(
            "org.springframework.expression.spel.SpelParseException", spel_text(name, text), cause
        )
        raise err from None
    return ast.Lit(t.start, t.end, JLong(value) if is_long else value)


def _real_literal(t: Token, is_float: bool) -> ast.Node:
    text = t.data or ""
    body = text[:-1] if text[-1:] in "fFdD" else text
    value = float(body)
    return ast.Lit(t.start, t.end, JFloat(value) if is_float else value)


def parse(text: str) -> ast.Node:
    """Parse a single expression body; raises :class:`JavaThrowable` or :class:`Unsupported`."""
    return Parser(text).parse()
