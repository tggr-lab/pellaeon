"""Arithmetic the model must not do in its head: a small expression evaluator over numbers the model passes.
No names from Python are reachable: the expression is parsed and walked, never eval'd.

    calculate("(19.895 + 11.785) / 2")        -> 15.84
    calculate("mean(19.895, 11.785)")         -> 15.84
    calculate("100 * 27 / 78")                -> 34.615...
    calculate("19.9", convert="A to nm")      -> 1.99
"""
from __future__ import annotations

import ast
import decimal
import math
import operator
import statistics
from typing import Any, Dict, List

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _many(args: List[Any]) -> List[float]:
    if len(args) == 1 and isinstance(args[0], list):
        args = args[0]
    if not args:
        raise ValueError("needs at least one number")
    return [float(a) for a in args]


def _round(x: Any, n: Any = 0) -> Any:
    """Rounded as the number is written in decimal, halves away from zero: 15.85 -> 15.9 and 2.5 -> 3. Python's round
    works on the binary value and rounds halves to even: 15.8 and 2."""
    if isinstance(n, bool) or not isinstance(n, int) or not -15 <= n <= 15:
        raise ValueError("round takes a whole number of decimals")
    if isinstance(x, bool) or not isinstance(x, (int, float)) or (isinstance(x, float) and not math.isfinite(x)):
        raise ValueError("round takes a number")
    d = decimal.Decimal(repr(x)).quantize(decimal.Decimal(1).scaleb(-n), rounding=decimal.ROUND_HALF_UP,
                                         context=decimal.Context(prec=700))
    return int(d) if n <= 0 else float(d)


_FUNCS = {
    "mean": lambda *a: statistics.fmean(_many(list(a))), "average": lambda *a: statistics.fmean(_many(list(a))),
    "sum": lambda *a: math.fsum(_many(list(a))), "min": lambda *a: min(_many(list(a))), "max": lambda *a: max(_many(list(a))),
    "median": lambda *a: statistics.median(_many(list(a))),
    "stdev": lambda *a: statistics.stdev(_many(list(a))), "count": lambda *a: len(_many(list(a))),
    "sqrt": math.sqrt, "abs": abs, "round": _round, "log": math.log, "log10": math.log10, "exp": math.exp,
    "percent": lambda part, whole: 100.0 * part / whole,
}
_CONSTS = {"pi": math.pi, "e": math.e}
# to the base unit of each kind
_UNITS = {"a": ("length", 1e-10), "å": ("length", 1e-10), "angstrom": ("length", 1e-10), "angstroms": ("length", 1e-10),
          "nm": ("length", 1e-9), "pm": ("length", 1e-12), "um": ("length", 1e-6), "µm": ("length", 1e-6),
          "a2": ("area", 1e-20), "å2": ("area", 1e-20), "a^2": ("area", 1e-20), "å^2": ("area", 1e-20), "å²": ("area", 1e-20),
          "nm2": ("area", 1e-18), "nm^2": ("area", 1e-18), "nm²": ("area", 1e-18),
          "a3": ("volume", 1e-30), "å3": ("volume", 1e-30), "a^3": ("volume", 1e-30), "å^3": ("volume", 1e-30), "å³": ("volume", 1e-30),
          "nm3": ("volume", 1e-27), "nm^3": ("volume", 1e-27), "nm³": ("volume", 1e-27),
          "da": ("mass", 1.0), "kda": ("mass", 1e3), "mda": ("mass", 1e6),
          "deg": ("angle", math.pi / 180), "degree": ("angle", math.pi / 180), "degrees": ("angle", math.pi / 180),
          "rad": ("angle", 1.0), "radian": ("angle", 1.0), "radians": ("angle", 1.0),
          "kcal/mol": ("energy", 4.184), "kj/mol": ("energy", 1.0)}


def _walk(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _walk(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        left, right = _walk(node.left), _walk(node.right)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (left, right)):
            raise ValueError("operators take numbers; pass a list only to mean, sum, min, max, median, stdev or count")
        if isinstance(node.op, ast.Pow) and (abs(right) > 64 or abs(left) > 1e12):
            raise ValueError("exponent too large")
        return _BIN[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UN:
        val = _walk(node.operand)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            raise ValueError("a sign applies to a number, not a list")
        return _UN[type(node.op)](val)
    if isinstance(node, (ast.List, ast.Tuple)):
        if len(node.elts) > 2000:
            raise ValueError("list too long")
        return [_walk(e) for e in node.elts]
    if isinstance(node, ast.Name) and node.id.lower() in _CONSTS:
        return _CONSTS[node.id.lower()]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id.lower() in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id.lower()](*[_walk(a) for a in node.args])
    raise ValueError("only numbers, + - * / ** ( ) and these functions are allowed: " + ", ".join(sorted(_FUNCS)))


def _tidy(x: float) -> Any:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError("the expression did not give a number")
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        raise ValueError("the result is not a finite number")
    if isinstance(x, int) and abs(x) >= 10 ** 300:
        raise ValueError("the result is too large")      # an integer of thousands of digits cannot be written out
    if isinstance(x, int) or float(x).is_integer() and abs(x) < 1e15:
        return int(x)
    return float("%.10g" % x)


def calculate(expression: str, convert: str = "") -> Dict[str, Any]:
    expr = (expression or "").strip().replace("^", "**").replace("×", "*").replace("÷", "/").replace("−", "-")
    if not expr:
        return {"error": "Give an expression, e.g. '(19.895 + 11.785) / 2' or 'mean(19.895, 11.785)'."}
    if len(expr) > 2000:
        return {"error": "The expression is too long."}
    try:
        raw = _walk(ast.parse(expr, mode="eval"))
        value = _tidy(raw)
    except ZeroDivisionError:
        return {"error": "Division by zero."}
    except SyntaxError:
        return {"error": "Not a valid expression: %r. Use numbers with + - * / and functions such as mean(a, b)." % expression}
    except Exception as e:  # noqa: BLE001
        return {"error": "Cannot calculate %r: %s" % (expression, e)}
    out: Dict[str, Any] = {"expression": expression.strip(), "result": value}
    if isinstance(value, float):
        # from the computed value at 15 digits (float noise gone), not from the 10-digit result: 1.24999999999 -> 1.2
        exact = float("%.15g" % raw)
        out["rounded"] = {"1_decimal": _round(exact, 1), "2_decimals": _round(exact, 2), "3_decimals": _round(exact, 3)}
    if (convert or "").strip():
        parts = [p.strip().lower() for p in convert.lower().replace("->", " to ").replace(" in ", " to ").split(" to ")]
        if len(parts) != 2 or parts[0] not in _UNITS or parts[1] not in _UNITS:
            return {"error": "convert must be '<unit> to <unit>' with units from: %s" % ", ".join(sorted(_UNITS))}
        (k1, f1), (k2, f2) = _UNITS[parts[0]], _UNITS[parts[1]]
        if k1 != k2:
            return {"error": "Cannot convert %s (%s) to %s (%s)." % (parts[0], k1, parts[1], k2)}
        conv = _tidy(float(value) * f1 / f2)
        out["converted"] = {"from": parts[0], "to": parts[1], "result": conv}
    return out
