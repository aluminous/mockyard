"""Java exception chains as Orca reports them, plus the emulator's own "unsupported" signal.

Orca's ``ExpressionTransform`` builds the summary text from the thrown exception and the
deepest cause (``unwrapOriginalException``); :class:`JavaThrowable` keeps exactly that chain.
Message texts follow Spring 5.2.9 ``SpelMessage`` (``EL1007E: ...``).
"""

from __future__ import annotations

SPEL_EVAL = "org.springframework.expression.spel.SpelEvaluationException"
SPEL_PARSE = "org.springframework.expression.spel.SpelParseException"
PARSE = "org.springframework.expression.ParseException"
HELPER = "com.netflix.spinnaker.kork.expressions.SpelHelperFunctionException"
CONVERTER_NOT_FOUND = "org.springframework.core.convert.ConverterNotFoundException"
CONVERSION_FAILED = "org.springframework.core.convert.ConversionFailedException"
IAE = "java.lang.IllegalArgumentException"
NFE = "java.lang.NumberFormatException"
NPE = "java.lang.NullPointerException"
CCE = "java.lang.ClassCastException"
ARITHMETIC = "java.lang.ArithmeticException"
UOE = "java.lang.UnsupportedOperationException"
INDEX_OOB = "java.lang.IndexOutOfBoundsException"
STRING_INDEX_OOB = "java.lang.StringIndexOutOfBoundsException"
PATTERN_SYNTAX = "java.util.regex.PatternSyntaxException"


class JavaThrowable(Exception):
    """A Java exception: class name, ``getMessage()`` (may be ``None``) and cause."""

    def __init__(self, java_type: str, message: str | None, cause: JavaThrowable | None = None):
        super().__init__(message)
        self.java_type = java_type
        self.message = message
        self.cause = cause

    def root(self) -> JavaThrowable:
        e = self
        while e.cause is not None:
            e = e.cause
        return e


# Spring 5.2.9 SpelMessage subset: name -> (code, text). Texts use str.format placeholders.
_MESSAGES: dict[str, tuple[int, str]] = {
    "TYPE_CONVERSION_ERROR": (1001, "Type conversion problem, cannot convert from {0} to {1}"),
    "CONSTRUCTOR_INVOCATION_PROBLEM": (
        1003,
        "A problem occurred whilst attempting to construct an object of type '{0}' using "
        "arguments '{1}'",
    ),
    "CONSTRUCTOR_NOT_FOUND": (
        1002,
        "Constructor call: No suitable constructor found on type {0} for arguments {1}",
    ),
    "METHOD_NOT_FOUND": (1004, "Method call: Method {0} cannot be found on type {1}"),
    "TYPE_NOT_FOUND": (1005, "Type cannot be found '{0}'"),
    "FUNCTION_NOT_DEFINED": (1006, "Function '{0}' could not be found"),
    "PROPERTY_OR_FIELD_NOT_READABLE_ON_NULL": (
        1007,
        "Property or field '{0}' cannot be found on null",
    ),
    "PROPERTY_OR_FIELD_NOT_READABLE": (
        1008,
        "Property or field '{0}' cannot be found on object of type '{1}' - maybe not public or "
        "not valid?",
    ),
    "PROPERTY_OR_FIELD_NOT_WRITABLE_ON_NULL": (
        1009,
        "Property or field '{0}' cannot be set on null",
    ),
    "PROPERTY_OR_FIELD_NOT_WRITABLE": (
        1010,
        "Property or field '{0}' cannot be set on object of type '{1}' - maybe not public or "
        "not writable?",
    ),
    "METHOD_CALL_ON_NULL_OBJECT_NOT_ALLOWED": (
        1011,
        "Method call: Attempted to call method {0} on null context object",
    ),
    "CANNOT_INDEX_INTO_NULL_VALUE": (1012, "Cannot index into a null value"),
    "NOT_COMPARABLE": (1013, "Cannot compare instances of {0} and {1}"),
    "INCORRECT_NUMBER_OF_ARGUMENTS_TO_FUNCTION": (
        1014,
        "Incorrect number of arguments for function, {0} supplied but function takes {1}",
    ),
    "INVALID_TYPE_FOR_SELECTION": (1015, "Cannot perform selection on input data of type '{0}'"),
    "RESULT_OF_SELECTION_CRITERIA_IS_NOT_BOOLEAN": (
        1016,
        "Result of selection criteria is not boolean",
    ),
    "BETWEEN_RIGHT_OPERAND_MUST_BE_TWO_ELEMENT_LIST": (
        1017,
        "Right operand for the 'between' operator has to be a two-element list",
    ),
    "INVALID_PATTERN": (1018, "Pattern is not valid '{0}'"),
    "PROJECTION_NOT_SUPPORTED_ON_TYPE": (1019, "Projection is not supported on the type '{0}'"),
    "EXCEPTION_DURING_PROPERTY_READ": (
        1021,
        "A problem occurred whilst attempting to access the property '{0}': '{1}'",
    ),
    "EXCEPTION_DURING_FUNCTION_CALL": (
        1023,
        "A problem occurred whilst attempting to invoke the function '{0}': '{1}'",
    ),
    "ARRAY_INDEX_OUT_OF_BOUNDS": (1024, "The array has '{0}' elements, index '{1}' is invalid"),
    "COLLECTION_INDEX_OUT_OF_BOUNDS": (
        1025,
        "The collection has '{0}' elements, index '{1}' is invalid",
    ),
    "STRING_INDEX_OUT_OF_BOUNDS": (1026, "The string has '{0}' characters, index '{1}' is invalid"),
    "INDEXING_NOT_SUPPORTED_FOR_TYPE": (1027, "Indexing into type '{0}' is not supported"),
    "INSTANCEOF_OPERATOR_NEEDS_CLASS_OPERAND": (
        1028,
        "The operator 'instanceof' needs the right operand to be a class, not a '{0}'",
    ),
    "OPERATOR_NOT_SUPPORTED_BETWEEN_TYPES": (
        1030,
        "The operator '{0}' is not supported between objects of type '{1}' and '{2}'",
    ),
    "NOT_AN_INTEGER": (1035, "The value '{0}' cannot be parsed as an int"),
    "NOT_A_LONG": (1036, "The value '{0}' cannot be parsed as a long"),
    "INVALID_FIRST_OPERAND_FOR_MATCHES_OPERATOR": (
        1037,
        "First operand to matches operator must be a string. '{0}' is not",
    ),
    "INVALID_SECOND_OPERAND_FOR_MATCHES_OPERATOR": (
        1038,
        "Second operand to matches operator must be a string. '{0}' is not",
    ),
    "NOT_A_REAL": (1040, "The value '{0}' cannot be parsed as a double"),
    "MORE_INPUT": (
        1041,
        "After parsing a valid expression, there is still more data in the expression: '{0}'",
    ),
    "RIGHT_OPERAND_PROBLEM": (1042, "Problem parsing right operand"),
    "NOT_EXPECTED_TOKEN": (1043, "Unexpected token. Expected '{0}' but was '{1}'"),
    "OOD": (1044, "Unexpectedly ran out of input"),
    "NON_TERMINATING_DOUBLE_QUOTED_STRING": (1045, 'Cannot find terminating " for string'),
    "NON_TERMINATING_QUOTED_STRING": (1046, "Cannot find terminating ' for string"),
    "REAL_CANNOT_BE_LONG": (1048, "Real number cannot be suffixed with a long (L or l) suffix"),
    "UNEXPECTED_DATA_AFTER_DOT": (1049, "Unexpected data after '.': '{0}'"),
    "MISSING_CONSTRUCTOR_ARGS": (
        1050,
        "The arguments '(...)' for the constructor call are missing",
    ),
    "RUN_OUT_OF_ARGUMENTS": (1051, "Unexpectedly ran out of arguments"),
    "INVALID_BEAN_REFERENCE": (
        1059,
        "@ or & can only be followed by an identifier or a quoted name",
    ),
    "UNEXPECTED_ESCAPE_CHAR": (1065, "Unexpected escape character"),
    "NOT_ASSIGNABLE": (1068, "The expression component '{0}' is not assignable"),
    "MISSING_CHARACTER": (1069, "Missing expected character '{0}'"),
    "LEFT_OPERAND_PROBLEM": (1070, "Problem parsing left operand"),
    "MISSING_SELECTION_EXPRESSION": (
        1071,
        "A required selection expression has not been specified",
    ),
    "FLAWED_PATTERN": (
        1073,
        "Failed to efficiently evaluate pattern '{0}': consider redesigning it",
    ),
}


def spel_text(name: str, *inserts: object) -> str:
    """``SpelMessage.formatMessage``: ``EL1007E: ...``. Missing inserts print as ``{n}``."""
    code, text = _MESSAGES[name]
    args = [_java_str(i) for i in inserts]
    out = text
    for idx in range(10):
        token = "{" + str(idx) + "}"
        if token in out and idx < len(args):
            out = out.replace(token, args[idx])
    return f"EL{code:04d}E: {out}"


def _java_str(v: object) -> str:
    return "null" if v is None else str(v)


def spel_error(name: str, *inserts: object, cause: JavaThrowable | None = None) -> JavaThrowable:
    return JavaThrowable(SPEL_EVAL, spel_text(name, *inserts), cause)


class SpelParseError(JavaThrowable):
    """``SpelParseException`` or ``ParseException``: the message carries expression + position."""

    def __init__(self, expression: str, position: int, simple: str, java_type: str = SPEL_PARSE):
        detailed = (
            f"Expression [{expression}] @{position}: {simple}"
            if position >= 0
            else (f"Expression [{expression}]: {simple}")
        )
        super().__init__(java_type, detailed)
        self.expression = expression
        self.position = position
        self.simple = simple


def spel_parse_error(expression: str, position: int, name: str, *inserts: object) -> SpelParseError:
    return SpelParseError(expression, position, spel_text(name, *inserts))


class Unsupported(Exception):
    """The emulator cannot reproduce this expression (as opposed to Orca failing it)."""
