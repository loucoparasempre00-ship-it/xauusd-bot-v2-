#!/usr/bin/env python3
"""
Fase 1 — constrói a base histórica de padrões M5 e seus resultados +1/+2/+3.

Fonte exclusiva: data/graficos.db.gz (SQLite compactado com GZIP).
Saída: data/projecao_3_velas_m5_historico.json

O script é deliberadamente conservador: se não conseguir identificar sem
ambiguidade a tabela/colunas OHLC/timeframe, interrompe sem gerar estatística.
Não altera nenhum banco de dados.
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import statistics
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "data" / "graficos.db.gz"
OUTPUT = ROOT / "data" / "projecao_3_velas_m5_historico.json"

PATTERN_CANDLES = 6
HORIZONS = (1, 2, 3)
# Um bloco usa 6 candles para reconhecer o padrão e 3 para medir os resultados.
# Passo 9 impede que dois registros da base compartilhem candles ou outcomes.
BLOCK_SIZE = PATTERN_CANDLES + max(HORIZONS)

ALIASES = {
    "time": ("data_hora", "datetime", "timestamp", "time", "data", "open_time"),
    "open": ("abertura", "open", "o"),
    "high": ("maxima", "máxima", "high", "max", "h"),
    "low": ("minima", "mínima", "low", "min", "l"),
    "close": ("fechamento", "close", "c"),
    "tf": ("timeframe", "periodo", "período", "interval", "tf", "tempo_grafico"),
}


def norm(value: str) -> str:
    return str(value).strip().lower()


def choose_column(columns, aliases, required=True):
    by_name = {norm(c): c for c in columns}
    matches = [by_name[a] for a in aliases if a in by_name]
    if len(matches) > 1:
        raise RuntimeError(f"Colunas ambiguas para {aliases}: {matches}")
    if not matches:
        if required:
            raise RuntimeError(f"Nenhuma coluna encontrada para {aliases}; disponíveis: {columns}")
        return None
    return matches[0]


def discover_table(conn):
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )]
    candidates = []
    for table in tables:
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        try:
            mapping = {
                key: choose_column(cols, aliases, required=(key != "tf"))
                for key, aliases in ALIASES.items()
            }
        except RuntimeError:
            continue
        candidates.append((table, mapping))
    if len(candidates) != 1:
        detail = [name for name, _ in candidates]
        raise RuntimeError(
            "Não foi possível identificar uma única tabela OHLC. "
            f"Tabelas candidatas: {detail}; tabelas existentes: {tables}"
        )
    return candidates[0]


def parse_time(value):
    if isinstance(value, (int, float)):
        # Aceita epoch em segundos ou milissegundos.
        number = float(value)
        if number > 10_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    return str(value)


def load_candles(conn, table, mapping):
    q = lambda name: '"' + str(name).replace('"', '""') + '"'
    selected = [mapping[k] for k in ("time", "open", "high", "low", "close")]
    sql = "SELECT " + ", ".join(q(c) for c in selected)
    if mapping["tf"]:
        sql += ", " + q(mapping["tf"])
    sql += f" FROM {q(table)}"
    rows = conn.execute(sql).fetchall()
    if mapping["tf"]:
        rows = [r[:5] for r in rows if norm(r[5]).replace(" ", "") in
                ("m5", "5m", "5min", "5mins", "300", "300s")]
    parsed = []
    for row in rows:
        try:
            ts = parse_time(row[0])
            o, h, l, c = map(float, row[1:5])
            if not all(map(lambda x: x == x and abs(x) != float("inf"), (o, h, l, c))):
                continue
            if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c, h):
                continue
            parsed.append({"time": ts, "open": o, "high": h, "low": l, "close": c})
        except (TypeError, ValueError, OverflowError):
            continue
    # Ordena e remove duplicidades por timestamp, mantendo o último registro.
    dedup = {c["time"]: c for c in parsed}
    return [dedup[t] for t in sorted(dedup)]


def candle_features(c, scale):
    span = max(c["high"] - c["low"], scale * 0.01)
    body = c["close"] - c["open"]
    upper = c["high"] - max(c["open"], c["close"])
    lower = min(c["open"], c["close"]) - c["low"]
    return [
        body / span,
        upper / span,
        lower / span,
        span / scale,
    ]


def outcome(c):
    delta = c["close"] - c["open"]
    # Tolerância mínima para evitar classificar ruído numérico como direção.
    epsilon = max(abs(c["open"]) * 1e-10, 1e-10)
    if delta > epsilon:
        return "alta"
    if delta < -epsilon:
        return "baixa"
    return "neutro"


def build_records(candles):
    records = []
    # Blocos não sobrepostos: cada candle histórico participa de no máximo
    # um padrão ou de seus três resultados, evitando contar o mesmo movimento
    # várias vezes na base inicial.
    for start in range(0, len(candles) - BLOCK_SIZE + 1, BLOCK_SIZE):
        pattern = candles[start:start + PATTERN_CANDLES]
        future = candles[start + PATTERN_CANDLES:start + BLOCK_SIZE]
        ranges = [x["high"] - x["low"] for x in pattern]
        scale = statistics.median(r for r in ranges if r > 0) if any(r > 0 for r in ranges) else 0
        if scale <= 0:
            continue
        records.append({
            "inicio": pattern[0]["time"],
            "fim": pattern[-1]["time"],
            "features": [v for c in pattern for v in candle_features(c, scale)],
            "resultados": {
                f"+{h}": {
                    "direcao": outcome(future[h - 1]),
                    "abertura": future[h - 1]["open"],
                    "fechamento": future[h - 1]["close"],
                    "data_hora": future[h - 1]["time"],
                } for h in HORIZONS
            }
        })
    return records


def main():
    if not SOURCE.is_file():
        raise FileNotFoundError(f"Arquivo de origem não encontrado: {SOURCE}")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(suffix=".db") as temp:
        with gzip.open(SOURCE, "rb") as src, open(temp.name, "wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
        conn = sqlite3.connect(temp.name)
        try:
            table, mapping = discover_table(conn)
            candles = load_candles(conn, table, mapping)
        finally:
            conn.close()

    if len(candles) < BLOCK_SIZE:
        raise RuntimeError(
            f"Histórico M5 insuficiente: {len(candles)} candles válidos; "
            f"mínimo necessário: {BLOCK_SIZE}."
        )

    records = build_records(candles)
    if not records:
        raise RuntimeError("Nenhum padrão histórico válido foi construído.")

    summary = {}
    for h in HORIZONS:
        counts = {"alta": 0, "baixa": 0, "neutro": 0}
        for item in records:
            counts[item["resultados"][f"+{h}"]["direcao"]] += 1
        total = sum(counts.values())
        summary[f"+{h}"] = {
            "amostras": total,
            "alta_pct": round(counts["alta"] / total * 100, 4),
            "baixa_pct": round(counts["baixa"] / total * 100, 4),
            "neutro_pct": round(counts["neutro"] / total * 100, 4),
            "contagem": counts,
        }

    payload = {
        "versao": "0.1",
        "tipo": "base_historica_de_padroes_m5",
        "gerado_em_utc": datetime.now(timezone.utc).isoformat(),
        "fonte": "data/graficos.db.gz",
        "timeframe": "M5",
        "tabela_origem": table,
        "colunas_origem": mapping,
        "candles_validos_unicos": len(candles),
        "primeiro_candle": candles[0]["time"],
        "ultimo_candle": candles[-1]["time"],
        "candles_por_padrao": PATTERN_CANDLES,
        "passo_blocos": BLOCK_SIZE,
        "criterio_anti_sobreposicao": (
            "Blocos consecutivos de 9 candles sem sobreposição: "
            "6 candles de padrão + 3 candles de resultado."
        ),
        "criterio_resultado": (
            "Cada horizonte é classificado separadamente pela comparação "
            "do fechamento com a abertura; doji/neutro é contado à parte."
        ),
        "observacao": (
            "Frequências históricas descritivas; não são taxa de acerto validada "
            "nem garantia de direção futura. A amostragem em blocos não "
            "sobrepostos reduz a dependência entre observações, mas descarta "
            "parte dos candles."
        ),
        "resumo_resultados": summary,
        "padroes": records,
    }

    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Base histórica criada: {OUTPUT}")
    print(f"Tabela: {table} | Candles válidos: {len(candles)} | Padrões: {len(records)}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
