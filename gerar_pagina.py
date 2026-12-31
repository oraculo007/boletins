# -*- coding: utf-8 -*-
"""Gera qualidade_ar.html com os dados reais. Deixe na mesma pasta de qualidade_ar_diario.py.
    python gerar_pagina.py               # ontem
    python gerar_pagina.py 2026-12-28
"""
import json, math, sys
from datetime import date, datetime, timedelta
import pandas as pd
import types
try:
    import boletim_sala  # só é usado para o PDF
except ModuleNotFoundError:
    sys.modules["boletim_sala"] = types.ModuleType("boletim_sala")
import qualidade_ar_diario as q

q.ler_chave()
hoje = datetime.now(q.FUSO).date()
dia = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else hoje - timedelta(days=1)
if dia >= hoje:
    sys.exit("o dia ainda não terminou")

def limpo(v):
    return None if v is None or not math.isfinite(v) else round(float(v), 1)

cidade, sensor_id, lat, lon = q.SENSORES["santarem"]
ini = datetime.combine(dia, datetime.min.time())
try:
    h = q.calibrar(q.baixar(sensor_id, ini - timedelta(days=6), datetime.now(q.FUSO).replace(tzinfo=None)), lat, lon)
except q.SemDados as e:
    sys.exit(f"{cidade}: {e}")
horas, r = q.resumo_do_dia(h, dia)
if r is None:
    sys.exit("sem medições válidas no dia")

semana, vespera = [], None
for k in range(6, -1, -1):
    d = dia - timedelta(days=k)
    x = q.resumo_do_dia(h, d)[1]
    semana.append({"d": f"{d:%d/%m}", "iqar": limpo(x["iqar"]) if x and x["horas_validas"] >= 18 else None})
    if k == 1:
        vespera = x

sensores = []
for chave, (nome, *_) in q.SENSORES.items():
    x = r if chave == "santarem" else q.dia_em(chave, dia)
    sensores.append({"nome": nome + (" (AM)" if chave == "humaita" else "") + (" *" if chave in q.NAO_CONFERIDOS else ""),
                     "iqar": limpo(x["iqar"]) if x else None, "pm25": limpo(x["pm25_24h"]) if x else None,
                     "pm10": limpo(x["pm10_24h"]) if x else None, "horas": x["horas_validas"] if x else 0})
sensores.sort(key=lambda s: (s["horas"] < 18, -(s["iqar"] or 0)))

fim = pd.Timestamp(dia) + pd.Timedelta(days=1)
nota = "" if pd.Timestamp(dia) >= q.CALIBRADO_DESDE else (
    "Hora a hora: valor do sensor. A média do dia e o índice usam a calibração." if fim <= q.CALIBRADO_DESDE else
    f"Hora a hora: calibração a partir das {q.CALIBRADO_DESDE.hour}h. A média do dia e o índice usam a calibração.")
dados = {"lugar": q.lugar(cidade), "data": f"{dia:%d/%m/%Y}",
         "dia": {k: (limpo(v) if isinstance(v, float) else v) for k, v in r.items()},
         "texto": q.texto_do_dia(cidade, dia, r), "frases": q.destaques(r, vespera),
         "horas": [limpo(v) for v in horas["pm25_hora"]], "semana": semana, "sensores": sensores, "nota": nota}

# quadro "Agora": última hora medida e média das 24 horas que terminam nela
serie = []
for d in (hoje - timedelta(days=1), hoje):
    t = q.resumo_do_dia(h, d)[0]
    valores = [None] * 24 if t is None else [limpo(v) for v in t["pm25_hora"]]
    serie += [(d, n, v) for n, v in enumerate(valores)]
medidas = [i for i, x in enumerate(serie) if x[2] is not None]
if medidas:
    i = medidas[-1]
    d, hora, valor = serie[i]
    ult = [x[2] for x in serie[max(0, i - 23):i + 1] if x[2] is not None]
    dados["agora"] = {"data": f"{d:%d/%m}", "hora": hora, "pm25": valor,
                      "media": limpo(sum(ult) / len(ult)) if len(ult) >= 18 else None}

modelo = (q.PASTA / "modelo_pagina_ar.html").read_text(encoding="utf-8")
js = json.dumps(dados, ensure_ascii=False).replace("</", "<\\/")
(q.PASTA / "qualidade_ar.html").write_text(modelo.replace("/*DADOS*/null", js), encoding="utf-8")
print("pronto:", q.PASTA / "qualidade_ar.html")

# código para o widget HTML do Elementor: a página vai isolada num iframe, sempre clara
import html, re
pagina = (q.PASTA / "qualidade_ar.html").read_text(encoding="utf-8")
pagina = re.sub(r"@media\(prefers-color-scheme:dark\)\{:root\{[^}]*\}\}", "", pagina)
bloco = ('<iframe title="Qualidade do ar" style="width:100%;height:1600px;border:0" '
         'onload="var f=this,a=function(){f.style.height=f.contentDocument.body.scrollHeight+\'px\'};a();addEventListener(\'resize\',a)" '
         f'srcdoc="{html.escape(pagina)}"></iframe>')
(q.PASTA / "para_elementor.txt").write_text(bloco, encoding="utf-8")
print("Elementor:", q.PASTA / "para_elementor.txt")
