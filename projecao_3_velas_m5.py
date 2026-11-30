#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compara os seis candles M5 atuais com a base historica e projeta +1/+2/+3."""
import json
import math
import sqlite3
import statistics
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "xauusd.db"
HISTORY = ROOT / "data" / "projecao_3_velas_m5_historico.json"
OUTPUT = ROOT / "data" / "projecao_3_velas_m5.json"
PATTERN_CANDLES = 6
NEIGHBORS = 50
MIN_NEIGHBORS = 20
HORIZONS = ("+1", "+2", "+3")


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def features(candles):
    ranges = [c["maxima"] - c["minima"] for c in candles]
    positive = [x for x in ranges if x > 0]
    if len(positive) != len(candles):
        raise RuntimeError("Os seis candles atuais precisam ter amplitude positiva.")
    scale = statistics.median(positive)
    vector = []
    for c, span in zip(candles, ranges):
        body = c["fechamento"] - c["abertura"]
        upper = c["maxima"] - max(c["abertura"], c["fechamento"])
        lower = min(c["abertura"], c["fechamento"]) - c["minima"]
        vector.extend((body / span, upper / span, lower / span, span / scale))
    return vector, scale


def main():
    if not HISTORY.is_file() or not DB.is_file():
        raise FileNotFoundError("Banco central ou base historica nao encontrado.")
    history = json.loads(HISTORY.read_text(encoding="utf-8"))
    if history.get("tipo") != "base_historica_de_padroes_m5":
        raise RuntimeError("O JSON historico nao tem o formato esperado.")
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        candles = [dict(r) for r in conn.execute("""
            SELECT data_hora, abertura, maxima, minima, fechamento
            FROM m5 ORDER BY data_hora DESC LIMIT 30
        """)]
    finally:
        conn.close()
    now = datetime.now(timezone.utc)
    closed = []
    for c in reversed(candles):
        ts = parse_time(c.get("data_hora"))
        try:
            vals = [float(c[k]) for k in ("abertura", "maxima", "minima", "fechamento")]
        except (TypeError, ValueError):
            continue
        if ts is None or ts + timedelta(minutes=5) > now:
            continue
        o, h, l, cl = vals
        if not all(math.isfinite(x) for x in vals) or l <= 0 or h < max(o, cl, l) or l > min(o, cl, h):
            continue
        closed.append({"data_hora": c["data_hora"], "abertura": o, "maxima": h, "minima": l, "fechamento": cl})
    if len(closed) < PATTERN_CANDLES:
        raise RuntimeError("Menos de seis candles M5 fechados no banco central.")
    current = closed[-PATTERN_CANDLES:]
    current_start = parse_time(current[0]["data_hora"])
    vector, current_scale = features(current)

    # Exclui padrões que coincidam temporalmente com o trecho atual, evitando
    # que os mesmos candles apareçam simultaneamente na consulta e no historico.
    candidates = []
    for item in history.get("padroes", []):
        end = parse_time(item.get("fim"))
        values = item.get("features")
        outcomes = item.get("resultados")
        if end is None or current_start is None or end >= current_start:
            continue
        if not isinstance(values, list) or len(values) != len(vector) or not isinstance(outcomes, dict):
            continue
        try:
            distance = math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(vector, values)) / len(vector))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(distance):
            continue
        candidates.append((distance, item))
    candidates.sort(key=lambda x: x[0])
    selected = candidates[:NEIGHBORS]
    status = "pronto" if len(selected) >= MIN_NEIGHBORS else "amostra_insuficiente"
    projections = {}
    if selected:
        for horizon in HORIZONS:
            counts = {"alta": 0, "baixa": 0, "neutro": 0}
            for _, item in selected:
                direction = item["resultados"].get(horizon, {}).get("direcao")
                if direction in counts:
                    counts[direction] += 1
            total = sum(counts.values())
            projections[horizon] = {
                "alta_pct": round(counts["alta"] / total * 100, 2) if total else None,
                "baixa_pct": round(counts["baixa"] / total * 100, 2) if total else None,
                "neutro_pct": round(counts["neutro"] / total * 100, 2) if total else None,
                "contagem": counts,
                "amostras": total,
                "direcao_mais_frequente": max(counts, key=counts.get).upper() if total else "INDEFINIDA",
            }
    else:
        projections = {h: {"alta_pct": None, "baixa_pct": None, "neutro_pct": None, "contagem": {"alta": 0, "baixa": 0, "neutro": 0}, "amostras": 0, "direcao_mais_frequente": "INDEFINIDA"} for h in HORIZONS}

    ranges_now = [c["maxima"] - c["minima"] for c in current]
    typical_range = statistics.median(ranges_now)
    last_close = current[-1]["fechamento"]
    # Altura corporal ilustrativa, nao estimativa estatistica de preco.
    schematic = []
    cursor = last_close
    for h in HORIZONS:
        p = projections[h]
        direction = p["direcao_mais_frequente"]
        body = typical_range * 0.30
        close = cursor + body if direction == "ALTA" else cursor - body if direction == "BAIXA" else cursor
        schematic.append({"horizonte": h, "abertura_esquematica": round(cursor, 5), "fechamento_esquematico": round(close, 5), "direcao_dominante": direction, "altura_ilustrativa": round(body, 5)})
        cursor = close

    result = {
        "versao": "0.1",
        "tipo": "PROJECAO_CONDICIONAL_3_VELAS_M5",
        "status": status,
        "gerado_em_utc": now.isoformat(timespec="seconds"),
        "referencia_m5": current[-1]["data_hora"],
        "preco_referencia": last_close,
        "candles_usados_no_padrao": PATTERN_CANDLES,
        "inicio_padrao_atual": current[0]["data_hora"],
        "fim_padrao_atual": current[-1]["data_hora"],
        "historico_total": len(history.get("padroes", [])),
        "padroes_historicos_elegiveis": len(candidates),
        "vizinhos_utilizados": len(selected),
        "vizinhos_planejados": NEIGHBORS,
        "distancia_media_vizinhos": round(statistics.mean(x[0] for x in selected), 6) if selected else None,
        "distancia_melhor_vizinho": round(selected[0][0], 6) if selected else None,
        "projecoes": projections,
        "velas_esquematicas": schematic,
        "nota": "Probabilidades condicionais calculadas separadamente entre os padroes historicos mais semelhantes. Nao sao garantia nem taxa de acerto validada. As alturas das tres velas sao apenas ilustrativas, calculadas como 30% da amplitude mediana recente; nao sao previsao de preco.",
        "criterio_comparacao": "Vetor de 24 caracteristicas: corpo, pavio superior, pavio inferior e amplitude normalizada em cada um dos seis candles. Distancia euclidiana media por caracteristica. Utilizados ate 50 vizinhos mais proximos.",
        "criterio_anti_sobreposicao": "Amostras historicas cujo fim seja igual ou posterior ao inicio do padrao atual sao excluidas."
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PROJECAO CONDICIONAL GERADA")
    print("Status:", status, "| vizinhos:", len(selected), "| historico elegivel:", len(candidates))
    for h, values in projections.items():
        print(h, values)
    print("Saida:", OUTPUT)


if __name__ == "__main__":
    main()
