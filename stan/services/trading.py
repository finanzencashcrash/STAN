"""Read-only Trading-Auswertung (Blueprint §15 Tradingvertrag). Python rechnet, LLM interpretiert nur.

Kein Order-/Transfer-Tool existiert in STAN. MT5-/Broker-Exporte werden als normale Dokumente (CSV/XLSX)
importiert und hier statistisch ausgewertet.
"""

from __future__ import annotations

from decimal import Decimal

from ..calc.finance import D, money

TRADING_CONTRACT = {"decision_source": ["python_analytics", "strategy_engine"], "execution_source": ["mt5"],
                    "llm_role": "interpretation_only", "autonomous_llm_orders": False}


def stats(app, scope: str, dataset_id: str, profit_column: str, symbol_column: str | None = None) -> dict:
    ds = app.tables.get(scope, dataset_id)
    if not ds:
        raise ValueError("Datensatz unbekannt")
    cols = {c["sql"] for c in ds.columns}
    if profit_column not in cols or (symbol_column and symbol_column not in cols):
        raise ValueError(f"Spalte unbekannt. Verfügbar: {', '.join(sorted(cols))}")
    sel = f'"{profit_column}"' + (f', "{symbol_column}"' if symbol_column else "")
    rows = app.tables.query(scope, [dataset_id], f'SELECT {sel} FROM "{ds.sql_table}" WHERE "{profit_column}" IS NOT NULL')["rows"]
    profits = []
    for r in rows:
        try:
            profits.append(D(r[profit_column]))
        except Exception:
            continue
    if not profits:
        return {"trades": 0}
    wins = [p for p in profits if p > 0]
    losses = [p for p in profits if p < 0]
    equity, peak, max_dd = Decimal(0), Decimal(0), Decimal(0)
    for p in profits:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    out = {
        "trades": len(profits), "gewinner": len(wins), "verlierer": len(losses),
        "trefferquote_prozent": money(Decimal(len(wins)) / len(profits) * 100),
        "netto": money(sum(profits)), "durchschnitt_gewinn": money(sum(wins) / len(wins)) if wins else "0.00",
        "durchschnitt_verlust": money(sum(losses) / len(losses)) if losses else "0.00",
        "profit_factor": money(sum(wins) / abs(sum(losses))) if losses else None,
        "max_drawdown": money(max_dd), "hinweis": "Nur Auswertung, keine Handelsentscheidung.",
    }
    if symbol_column:
        per: dict[str, Decimal] = {}
        for r in rows:
            try:
                per[str(r[symbol_column])] = per.get(str(r[symbol_column]), Decimal(0)) + D(r[profit_column])
            except Exception:
                continue
        out["netto_je_symbol"] = {k: money(v) for k, v in sorted(per.items(), key=lambda x: x[1])}
    return out
