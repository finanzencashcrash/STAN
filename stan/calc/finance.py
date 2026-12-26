"""Deterministische Rechenlogik (Blueprint §15, E08). Das LLM ruft diese Funktionen auf, rechnet nie selbst.

Geld in Decimal, Rundung ROUND_HALF_UP auf 2 Stellen für Ausgaben. Gleiche Inputs => gleiche Zahlen.
"""

from __future__ import annotations

import ast
import math
import operator
from decimal import ROUND_HALF_UP, Decimal, getcontext

getcontext().prec = 28

CENT = Decimal("0.01")


class CalcError(Exception):
    pass


def D(x) -> Decimal:
    if isinstance(x, Decimal):
        return x
    if isinstance(x, str):
        x = x.strip().replace(" ", "")
        if "," in x and "." in x:
            x = x.replace(".", "").replace(",", ".")
        else:
            x = x.replace(",", ".")
    try:
        return Decimal(str(x))
    except Exception as exc:
        raise CalcError(f"keine Zahl: {x!r}") from exc


def money(x) -> str:
    return str(D(x).quantize(CENT, rounding=ROUND_HALF_UP))


def npv(rate, cashflows: list, t0: bool = True) -> Decimal:
    """Kapitalwert. cashflows[0] ist (bei t0=True) die Zahlung in Periode 0 (meist negativ)."""
    r = D(rate)
    if r <= -1:
        raise CalcError("Zinssatz muss > -100 % sein")
    total = Decimal(0)
    for i, cf in enumerate(cashflows):
        t = i if t0 else i + 1
        total += D(cf) / (1 + r) ** t
    return total


def irr(cashflows: list, lo: float = -0.99, hi: float = 10.0, tol: float = 1e-10) -> Decimal:
    cfs = [D(c) for c in cashflows]
    if not (any(c < 0 for c in cfs) and any(c > 0 for c in cfs)):
        raise CalcError("IRR braucht positive und negative Zahlungen")
    f = lambda r: sum(float(c) / (1 + r) ** i for i, c in enumerate(cfs))  # noqa: E731
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        raise CalcError("kein Vorzeichenwechsel im Suchintervall – IRR nicht eindeutig bestimmbar")
    for _ in range(300):
        mid = (lo + hi) / 2
        fm = f(mid)
        if abs(fm) < tol:
            break
        if flo * fm < 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return D(round((lo + hi) / 2, 10))


def annuity_payment(principal, rate_per_period, periods: int) -> Decimal:
    p, r, n = D(principal), D(rate_per_period), int(periods)
    if n <= 0:
        raise CalcError("Perioden > 0")
    if r == 0:
        return p / n
    return p * r / (1 - (1 + r) ** -n)


def compound(principal, rate_per_period, periods: int, contribution=0) -> Decimal:
    p, r, c = D(principal), D(rate_per_period), D(contribution)
    total = p
    for _ in range(int(periods)):
        total = total * (1 + r) + c
    return total


def position_size(account, risk_pct, entry, stop, contract_size=1) -> dict:
    """Positionsgröße nach Risiko. Reine Rechnung, KEINE Order, keine Empfehlung."""
    acc, rp, e, s, cs = D(account), D(risk_pct), D(entry), D(stop), D(contract_size)
    risk_amount = acc * rp / 100
    per_unit = abs(e - s) * cs
    if per_unit == 0:
        raise CalcError("Entry und Stop dürfen nicht gleich sein")
    units = (risk_amount / per_unit).quantize(Decimal("0.0001"), rounding="ROUND_DOWN")
    return {"risk_amount": money(risk_amount), "risk_per_unit": str(per_unit), "units": str(units),
            "hinweis": "Nur Rechnung. Keine Handelsentscheidung."}


def weighted_average(values: list, weights: list) -> Decimal:
    if len(values) != len(weights) or not values:
        raise CalcError("gleich viele Werte und Gewichte nötig")
    w = sum(D(x) for x in weights)
    if w == 0:
        raise CalcError("Gewichtssumme 0")
    return sum(D(v) * D(g) for v, g in zip(values, weights)) / w


def percent_change(old, new) -> Decimal:
    o = D(old)
    if o == 0:
        raise CalcError("Ausgangswert 0")
    return (D(new) - o) / o * 100


# ---------- sicherer Ausdrucksrechner (nur Arithmetik) ----------
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sqrt": lambda x: D(math.sqrt(float(x))), "abs": abs, "round": lambda x, n=0: round(D(x), int(n)),
          "min": min, "max": max, "ln": lambda x: D(math.log(float(x))), "log10": lambda x: D(math.log10(float(x))),
          "exp": lambda x: D(math.exp(float(x)))}


def evaluate(expr: str) -> Decimal:
    if len(expr) > 400:
        raise CalcError("Ausdruck zu lang")
    expr = expr.replace("^", "**").replace("×", "*").replace("÷", "/")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise CalcError(f"ungültiger Ausdruck: {exc.msg}") from exc

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return D(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(b) > 1000:
                raise CalcError("Exponent zu groß")
            return _OPS[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS and not n.keywords:
            return D(_FUNCS[n.func.id](*[ev(a) for a in n.args]))
        raise CalcError("nur Zahlen, + - * / ** % und sqrt/abs/round/min/max/ln/log10/exp erlaubt")

    try:
        return ev(tree)
    except ZeroDivisionError as exc:
        raise CalcError("Division durch 0") from exc
    except ArithmeticError as exc:
        raise CalcError(str(exc)) from exc


# ---------- What-if-Werkbank (E08) ----------
def whatif_npv(rate, cashflows: list, scenarios: dict | None = None, sensitivity: list | None = None) -> dict:
    """Basis-/Best-/Worst-Case: scenarios = {"best": {"rate": 0.05, "cf_factor": 1.1}, ...}."""
    base = npv(rate, cashflows)
    out = {"basis": {"rate": str(D(rate)), "npv": money(base)}}
    for name, s in (scenarios or {}).items():
        r = D(s.get("rate", rate))
        f = D(s.get("cf_factor", 1))
        cfs = [D(cashflows[0])] + [D(c) * f for c in cashflows[1:]]
        out[name] = {"rate": str(r), "cf_factor": str(f), "npv": money(npv(r, cfs))}
    if sensitivity:
        out["sensitivität_zins"] = {str(D(r)): money(npv(r, cashflows)) for r in sensitivity}
    return out


FUNCTIONS = {
    "npv": lambda a: {"npv": money(npv(a["rate"], a["cashflows"], a.get("t0", True)))},
    "irr": lambda a: {"irr": str(irr(a["cashflows"])), "irr_prozent": str((irr(a["cashflows"]) * 100).quantize(CENT))},
    "annuity": lambda a: {"rate": money(annuity_payment(a["principal"], a["rate"], a["periods"]))},
    "compound": lambda a: {"endwert": money(compound(a["principal"], a["rate"], a["periods"], a.get("contribution", 0)))},
    "position_size": lambda a: position_size(a["account"], a["risk_pct"], a["entry"], a["stop"], a.get("contract_size", 1)),
    "weighted_average": lambda a: {"ergebnis": str(weighted_average(a["values"], a["weights"]).quantize(Decimal("0.0001")))},
    "percent_change": lambda a: {"prozent": str(percent_change(a["old"], a["new"]).quantize(CENT))},
    "expression": lambda a: {"ergebnis": str(evaluate(a["expression"]).normalize())},
    "whatif_npv": lambda a: whatif_npv(a["rate"], a["cashflows"], a.get("scenarios"), a.get("sensitivity")),
}


def run(function: str, args: dict) -> dict:
    fn = FUNCTIONS.get(function)
    if not fn:
        raise CalcError(f"unbekannte Funktion {function}; verfügbar: {', '.join(FUNCTIONS)}")
    try:
        return fn(args)
    except KeyError as exc:
        raise CalcError(f"Parameter fehlt: {exc.args[0]}") from exc
    except (TypeError, ValueError, AttributeError, ArithmeticError) as exc:
        raise CalcError(f"Die Angaben passen nicht zu {function}: {', '.join(f'{k}={v!r}' for k, v in args.items())[:200] or 'keine'}") from exc
