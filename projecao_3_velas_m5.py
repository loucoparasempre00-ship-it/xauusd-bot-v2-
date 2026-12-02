#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Projeta as tres velas M5 com um metodo especifico por horizonte."""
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
LOGISTIC_L2 = 1.0
LOGISTIC_STEPS = 1800
LOGISTIC_RATE = 0.08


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


def direction_counts(items, horizon):
    counts = {"alta": 0, "baixa": 0, "neutro": 0}
    for _, item in items:
        direction = item["resultados"].get(horizon, {}).get("direcao")
        if direction in counts:
            counts[direction] += 1
    total = sum(counts.values())
    return {
        "alta_pct": round(counts["alta"] / total * 100, 2) if total else None,
        "baixa_pct": round(counts["baixa"] / total * 100, 2) if total else None,
        "neutro_pct": round(counts["neutro"] / total * 100, 2) if total else None,
        "contagem": counts,
        "amostras": total,
        "direcao_mais_frequente": max(counts, key=counts.get).upper() if total else "INDEFINIDA",
    }


def sigmoid(value):
    if value >= 0:
        z = math.exp(-min(value, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(value, -60.0))
    return z / (1.0 + z)


def logistic_probability(training, vector, horizon):
    """Regressao logistica binaria L2, padronizada e treinada sem dados futuros."""
    samples = []
    for item in training:
        outcome = item.get("resultados", {}).get(horizon, {})
        direction = outcome.get("direcao")
        values = item.get("features")
        if direction not in ("alta", "baixa") or not isinstance(values, list) or len(values) != len(vector):
            continue
        try:
            row = [float(x) for x in values]
            if not all(math.isfinite(x) for x in row):
                continue
            samples.append((row, 1.0 if direction == "alta" else 0.0))
        except (TypeError, ValueError):
            continue
    if len(samples) < 30 or len({y for _, y in samples}) < 2:
        raise RuntimeError(f"Dados insuficientes para regressao logistica em {horizon}: {len(samples)} amostras direcionais.")

    width = len(vector)
    means = [sum(row[j] for row, _ in samples) / len(samples) for j in range(width)]
    variances = [sum((row[j] - means[j]) ** 2 for row, _ in samples) / len(samples) for j in range(width)]
    scales = [math.sqrt(v) if v > 1e-12 else 1.0 for v in variances]
    x = [[(row[j] - means[j]) / scales[j] for j in range(width)] for row, _ in samples]
    y = [target for _, target in samples]
    weights = [0.0] * width
    bias = 0.0
    n = len(x)

    for _ in range(LOGISTIC_STEPS):
        grad_b = 0.0
        grad_w = [0.0] * width
        for row, target in zip(x, y):
            probability = sigmoid(bias + sum(w * value for w, value in zip(weights, row)))
            error = probability - target
            grad_b += error
            for j, value in enumerate(row):
                grad_w[j] += error * value
        bias -= LOGISTIC_RATE * grad_b / n
        for j in range(width):
            grad_w[j] = grad_w[j] / n + LOGISTIC_L2 * weights[j] / n
            weights[j] -= LOGISTIC_RATE * grad_w[j]

    current = [(float(vector[j]) - means[j]) / scales[j] for j in range(width)]
    probability = sigmoid(bias + sum(w * value for w, value in zip(weights, current)))
    return probability, len(samples)


def indicator_projection(conn):
    """Pontua EMA9/21, RSI14 e MACD em M5/M15/H1; pesos TF 50/30/20."""
    timeframe_weights = {"M5": 0.50, "M15": 0.30, "H1": 0.20}
    scores = {}
    votes = {"alta": 0, "baixa": 0, "neutro": 0}
    for timeframe in ("M5", "M15", "H1"):
        row = conn.execute("""
            SELECT data, hora, ema9, ema21, rsi, macd, atr
            FROM indicadores WHERE timeframe=?
            ORDER BY data DESC, hora DESC LIMIT 1
        """, (timeframe,)).fetchone()
        if row is None or any(row[key] is None for key in ("ema9", "ema21", "rsi", "macd")):
            raise RuntimeError(f"Indicadores incompletos para {timeframe}; nao e seguro gerar +1.")
        components = [
            1.0 if float(row["ema9"]) > float(row["ema21"]) else -1.0 if float(row["ema9"]) < float(row["ema21"]) else 0.0,
            1.0 if float(row["rsi"]) > 50.0 else -1.0 if float(row["rsi"]) < 50.0 else 0.0,
            1.0 if float(row["macd"]) > 0 else -1.0 if float(row["macd"]) < 0 else 0.0,
        ]
        score = sum(components) / len(components)
        scores[timeframe] = {
            "referencia": row["data"] + " " + row["hora"],
            "score": round(score, 4),
            "ema9_vs_ema21": "ALTA" if components[0] > 0 else "BAIXA" if components[0] < 0 else "NEUTRO",
            "rsi14": float(row["rsi"]),
            "sinal_rsi": "ALTA" if components[1] > 0 else "BAIXA" if components[1] < 0 else "NEUTRO",
            "macd": float(row["macd"]),
            "sinal_macd": "ALTA" if components[2] > 0 else "BAIXA" if components[2] < 0 else "NEUTRO",
            "atr14": float(row["atr"]) if row["atr"] is not None else None,
            "peso": timeframe_weights[timeframe],
        }
        for component in components:
            votes["alta" if component > 0 else "baixa" if component < 0 else "neutro"] += 1

    combined = sum(scores[tf]["score"] * timeframe_weights[tf] for tf in timeframe_weights)
    alta = max(20.0, min(80.0, 50.0 + 30.0 * combined))
    baixa = 100.0 - alta
    direction = "ALTA" if alta > baixa else "BAIXA" if baixa > alta else "NEUTRO"
    return {
        "alta_pct": round(alta, 2), "baixa_pct": round(baixa, 2), "neutro_pct": 0.0,
        "contagem": votes, "amostras": 9, "direcao_mais_frequente": direction,
        "metodo": "INDICADORES_EMA_RSI_MACD",
        "pesos_timeframes": timeframe_weights, "detalhe_indicadores": scores,
        "nota_calibracao": "Probabilidade indicativa derivada de score; ainda nao calibrada por backtest.",
    }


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
    vector, _ = features(current)

    candidates = []
    for item in history.get("padroes", []):
        end = parse_time(item.get("fim"))
        values = item.get("features")
        outcomes = item.get("resultados")
        if end is None or current_start is None or end >= current_start:
            continue
        if not isinstance(values, list) or len(values) != len(vector) or not isinstance(outcomes, dict):
            continue
        future_end = parse_time(outcomes.get("+3", {}).get("data_hora"))
        if future_end is not None and future_end >= current_start:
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
            projections[horizon] = direction_counts(selected, horizon)
    else:
        projections = {h: {"alta_pct": None, "baixa_pct": None, "neutro_pct": None,
                           "contagem": {"alta": 0, "baixa": 0, "neutro": 0},
                           "amostras": 0, "direcao_mais_frequente": "INDEFINIDA"} for h in HORIZONS}


    projections["+2"]["metodo"] = "KNN_50_VIZINHOS"
    projections["+2"]["peso_knn"] = 1.0
    projections["+2"]["peso_regressao_logistica"] = 0.0

    logistic_up, logistic_samples = logistic_probability(
        [item for _, item in candidates], vector, "+3"
    )
    knn = projections["+3"]
    knn_up = (knn["contagem"]["alta"] / knn["amostras"]) if knn["amostras"] else 0.5
    knn_down = (knn["contagem"]["baixa"] / knn["amostras"]) if knn["amostras"] else 0.5
    knn_neutral = (knn["contagem"]["neutro"] / knn["amostras"]) if knn["amostras"] else 0.0
    blended_up = 0.5 * knn_up + 0.5 * logistic_up
    blended_down = 0.5 * knn_down + 0.5 * (1.0 - logistic_up)
    blended_neutral = 0.5 * knn_neutral
    total = blended_up + blended_down + blended_neutral
    blended_up, blended_down, blended_neutral = [x / total for x in (blended_up, blended_down, blended_neutral)]
    knn["alta_pct"] = round(blended_up * 100, 2)
    knn["baixa_pct"] = round(blended_down * 100, 2)
    knn["neutro_pct"] = round(blended_neutral * 100, 2)
    knn["direcao_mais_frequente"] = max(
        (("alta", blended_up), ("baixa", blended_down), ("neutro", blended_neutral)),
        key=lambda x: x[1]
    )[0].upper()
    knn["metodo"] = "KNN_50_REGRESSAO_LOGISTICA_L2_50"
    knn["peso_knn"] = 0.5
    knn["peso_regressao_logistica"] = 0.5
    knn["regressao_logistica_alta_pct"] = round(logistic_up * 100, 2)
    knn["regressao_logistica_baixa_pct"] = round((1.0 - logistic_up) * 100, 2)
    knn["amostras_treinamento_logistica"] = logistic_samples

    mean_distance = statistics.mean(x[0] for x in selected) if selected else None
    if status != "pronto" or mean_distance is None:
        farol_color = "vermelho"
        farol_label = "SEM CONFIANCA"
    elif mean_distance <= 0.387639:
        farol_color = "verde"
        farol_label = "PADRAO COM ALTA SIMILARIDADE"
    elif mean_distance <= 0.459472:
        farol_color = "amarelo"
        farol_label = "SIMILARIDADE INTERMEDIARIA"
    else:
        farol_color = "vermelho"
        farol_label = "BAIXA SIMILARIDADE"
    farol = {
        h: {"cor": farol_color, "rotulo": farol_label,
            "distancia_media": round(mean_distance, 6) if mean_distance is not None else None,
            "criterio": "DISTANCIA_MEDIA_DOS_VIZINHOS"}
        for h in HORIZONS
    }
    operacao_permitida = status == "pronto" and farol_color == "verde"

    ranges_now = [c["maxima"] - c["minima"] for c in current]
    typical_range = statistics.median(ranges_now)
    last_close = current[-1]["fechamento"]
    schematic = []
    cursor = last_close
    for h in HORIZONS:
        p = projections[h]
        direction = p["direcao_mais_frequente"]
        body = typical_range * 0.30
        close = cursor + body if direction == "ALTA" else cursor - body if direction == "BAIXA" else cursor
        schematic.append({"horizonte": h, "abertura_esquematica": round(cursor, 5),
                          "fechamento_esquematico": round(close, 5),
                          "direcao_dominante": direction, "altura_ilustrativa": round(body, 5)})
        cursor = close

    result = {
        "versao": "0.2", "tipo": "PROJECAO_CONDICIONAL_3_VELAS_M5", "status": status,
        "gerado_em_utc": now.isoformat(timespec="seconds"),
        "referencia_m5": current[-1]["data_hora"], "preco_referencia": last_close,
        "candles_usados_no_padrao": PATTERN_CANDLES,
        "inicio_padrao_atual": current[0]["data_hora"], "fim_padrao_atual": current[-1]["data_hora"],
        "historico_total": len(history.get("padroes", [])),
        "padroes_historicos_elegiveis": len(candidates),
        "vizinhos_utilizados": len(selected), "vizinhos_planejados": NEIGHBORS,
        "distancia_media_vizinhos": round(mean_distance, 6) if mean_distance is not None else None,
        "distancia_melhor_vizinho": round(selected[0][0], 6) if selected else None,
        "projecoes": projections, "velas_esquematicas": schematic,
        "farol": farol, "modo_operacional": "SOMENTE_VERDE",
        "operacao_permitida": operacao_permitida,
        "nota": "Metodos por horizonte: +1 usa KNN de padroes historicos de seis candles; +2 permanece KNN; +3 permanece KNN e regressao logistica L2 em 50/50. Farol mede similaridade do padrao; operar somente quando verde. Faixas calibradas no backtest historico, sem garantia de resultado futuro. Alturas esquematicas sao ilustrativas, nao previsoes de preco.",
        "criterio_comparacao": "KNN: vetor de 24 caracteristicas e ate 50 vizinhos. Regressao: modelo logistico binario L2 padronizado, treinado apenas em padroes historicos anteriores a referencia atual.",
        "criterio_anti_sobreposicao": "Padroes e resultados historicos que avancem ate o inicio do padrao atual sao excluidos.",
        "configuracao_metodos": {
            "+1": "KNN de ate 50 padroes historicos semelhantes, com vetor de 24 caracteristicas de seis candles.",
            "+2": "KNN puro com ate 50 vizinhos.",
            "+3": "Media 50/50 das probabilidades KNN e regressao logistica L2; neutro preservado apenas pela parcela KNN."
        }
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PROJECAO CONDICIONAL GERADA")
    print("Status:", status, "| vizinhos:", len(selected), "| historico elegivel:", len(candidates))
    for h, values in projections.items():
        print(h, values)
    print("Saida:", OUTPUT)


if __name__ == "__main__":
    main()
