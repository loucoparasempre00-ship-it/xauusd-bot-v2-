#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Audita previsoes M5 +1/+2/+3 sem alterar os algoritmos de projecao."""
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "xauusd.db"
PROJECTION = ROOT / "data" / "projecao_3_velas_m5.json"
AUDIT = ROOT / "data" / "auditoria_projecoes_3_velas_m5.json"
HORIZONS = ("+1", "+2", "+3")
CANDLE_MINUTES = 5


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def direction(opening, closing):
    delta = float(closing) - float(opening)
    epsilon = max(abs(float(opening)) * 1e-10, 1e-10)
    if delta > epsilon:
        return "ALTA"
    if delta < -epsilon:
        return "BAIXA"
    return "NEUTRO"


def load_audit():
    if not AUDIT.is_file():
        return {
            "versao": 1,
            "tipo": "AUDITORIA_REAL_PROJECOES_3_VELAS_M5",
            "criterio": "Compara a direcao prevista com a direcao real da vela M5 correspondente; doji e NEUTRO.",
            "previsoes": [],
        }
    data = json.loads(AUDIT.read_text(encoding="utf-8"))
    if data.get("tipo") != "AUDITORIA_REAL_PROJECOES_3_VELAS_M5":
        raise RuntimeError("Arquivo de auditoria existente tem tipo inesperado; preservado sem alteracao.")
    if not isinstance(data.get("previsoes"), list):
        raise RuntimeError("Arquivo de auditoria sem lista de previsoes; preservado sem alteracao.")
    return data


def candle_at(connection, timestamp):
    row = connection.execute(
        "SELECT data_hora, abertura, fechamento FROM m5 WHERE data_hora=?",
        (timestamp.strftime("%Y-%m-%d %H:%M:%S"),),
    ).fetchone()
    return row


def update_pending(connection, records, now):
    updated = 0
    for record in records:
        reference = parse_time(record.get("referencia_m5"))
        if reference is None:
            continue
        outcomes = record.setdefault("resultados_reais", {})
        for horizon in HORIZONS:
            if horizon in outcomes:
                continue
            try:
                steps = int(horizon[1:])
            except (TypeError, ValueError):
                continue
            target_time = reference + timedelta(minutes=CANDLE_MINUTES * steps)
            candle_close_time = target_time + timedelta(minutes=CANDLE_MINUTES)
            if candle_close_time > now:
                continue
            row = candle_at(connection, target_time)
            if row is None:
                # Nao transforma ausencia temporaria de dado em erro/acerto.
                continue
            actual = direction(row["abertura"], row["fechamento"])
            predicted = record.get("direcoes_previstas", {}).get(horizon)
            if predicted not in ("ALTA", "BAIXA", "NEUTRO"):
                status = "SEM_DIRECAO_PREVISTA"
                correct = None
            else:
                status = "AVALIADA"
                correct = predicted == actual
            outcomes[horizon] = {
                "data_hora_real": row["data_hora"],
                "direcao_real": actual,
                "direcao_prevista": predicted,
                "status": status,
                "acerto": correct,
            }
            updated += 1
    return updated


def performance(records):
    summary = {}
    total_correct = 0
    total_evaluated = 0
    for horizon in HORIZONS:
        correct = 0
        wrong = 0
        pending = 0
        no_prediction = 0
        for record in records:
            result = record.get("resultados_reais", {}).get(horizon)
            if not result:
                pending += 1
            elif result.get("status") == "AVALIADA":
                if result.get("acerto") is True:
                    correct += 1
                else:
                    wrong += 1
            else:
                no_prediction += 1
        evaluated = correct + wrong
        accuracy = round(correct / evaluated * 100, 2) if evaluated else None
        summary[horizon] = {
            "acertos": correct,
            "erros": wrong,
            "avaliadas": evaluated,
            "pendentes": pending,
            "sem_direcao_prevista": no_prediction,
            "percentual_acerto": accuracy,
        }
        total_correct += correct
        total_evaluated += evaluated
    summary["geral"] = {
        "acertos": total_correct,
        "avaliadas": total_evaluated,
        "percentual_acerto": round(total_correct / total_evaluated * 100, 2) if total_evaluated else None,
    }
    return summary


def main():
    if not DB.is_file() or not PROJECTION.is_file():
        raise FileNotFoundError("Banco central ou arquivo de projecao ausente.")
    projection = json.loads(PROJECTION.read_text(encoding="utf-8"))
    if projection.get("tipo") != "PROJECAO_CONDICIONAL_3_VELAS_M5":
        raise RuntimeError("Arquivo de projecao tem formato inesperado.")
    reference = parse_time(projection.get("referencia_m5"))
    if reference is None:
        raise RuntimeError("Projecao sem referencia M5 valida.")

    audit = load_audit()
    records = audit["previsoes"]
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        now = datetime.now(timezone.utc)
        evaluated_now = update_pending(conn, records, now)

        existing = next((r for r in records if r.get("referencia_m5") == projection["referencia_m5"]), None)
        if existing is None:
            directions = {}
            probabilities = {}
            methods = {}
            for horizon in HORIZONS:
                item = projection.get("projecoes", {}).get(horizon, {})
                value = str(item.get("direcao_mais_frequente", "INDEFINIDA")).upper()
                directions[horizon] = value if value in ("ALTA", "BAIXA", "NEUTRO") else None
                probabilities[horizon] = {
                    "alta_pct": item.get("alta_pct"),
                    "baixa_pct": item.get("baixa_pct"),
                    "neutro_pct": item.get("neutro_pct"),
                }
                methods[horizon] = item.get("metodo", "NAO_INFORMADO")
            records.append({
                "referencia_m5": projection["referencia_m5"],
                "registrada_em_utc": now.isoformat(timespec="seconds"),
                "direcoes_previstas": directions,
                "probabilidades": probabilities,
                "metodos": methods,
                "resultados_reais": {},
            })
            existing = records[-1]

        summary = performance(records)
        audit["atualizado_em_utc"] = now.isoformat(timespec="seconds")
        audit["total_previsoes_registradas"] = len(records)
        audit["desempenho"] = summary
        temp = AUDIT.with_suffix(".tmp")
        temp.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(AUDIT)

        projection["auditoria_desempenho"] = {
            "criterio": "Acerto real = direcao prevista igual a direcao da vela M5 fechada; resultados pendentes nao entram no percentual.",
            "desempenho_acumulado": summary,
            "previsoes_registradas": len(records),
            "resultados_avaliados_nesta_execucao": evaluated_now,
            "arquivo_historico": "data/auditoria_projecoes_3_velas_m5.json",
        }
        temp_projection = PROJECTION.with_suffix(".tmp")
        temp_projection.write_text(json.dumps(projection, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_projection.replace(PROJECTION)
    finally:
        conn.close()

    print("AUDITORIA DAS PROJECOES M5")
    for horizon in HORIZONS:
        item = summary[horizon]
        pct = f'{item["percentual_acerto"]:.2f}%' if item["percentual_acerto"] is not None else "aguardando primeiras avaliacoes"
        print(f'{horizon}: {pct} | acertos={item["acertos"]} | erros={item["erros"]} | avaliadas={item["avaliadas"]} | pendentes={item["pendentes"]}')
    overall = summary["geral"]["percentual_acerto"]
    print("GERAL:", f"{overall:.2f}%" if overall is not None else "aguardando primeiras avaliacoes")
    print("Novos resultados avaliados nesta execucao:", evaluated_now)
    print("Historico:", AUDIT)


if __name__ == "__main__":
    main()
