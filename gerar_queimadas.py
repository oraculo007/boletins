# -*- coding: utf-8 -*-
"""Gera queimadas.html e para_elementor_queimadas.txt. Uso: python gerar_queimadas.py [AAAA-MM-DD]"""
import html, sys, types
from datetime import date, datetime, timedelta
try:
    import queimadas_sala  # só é usado para o PDF
except ModuleNotFoundError:
    sys.modules["queimadas_sala"] = types.ModuleType("queimadas_sala")
import queimadas_diario as q
import pandas as pd
import risco_pagina
import requests

def mapa(focos):
    xy = lambda lon, lat: f"{(lon + 59) * 60:.0f},{(2.8 - lat) * 60:.0f}"
    d = ""
    for f in q.ibge(q.URL_MALHA, "malha_pa.json")["features"]:
        g = f["geometry"]
        for poli in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
            d += "M" + "L".join(xy(p[0], p[1]) for p in poli[0]) + "Z"
    pontos = "".join(f"M{xy(x, y)}h0" for x, y in zip(focos["lon"], focos["lat"]))
    return ('<svg viewBox="0 0 790 760" role="img" aria-label="Mapa dos focos no Pará">'
            f'<path d="{d}" fill="#F3F4F1" stroke="#B9BFB8"/>'
            f'<path d="{pontos}" stroke="#C62828" stroke-width="7" stroke-linecap="round" opacity=".75"/></svg>')

def ano_anterior(dia):
    """Focos do Pará do dia 1 até o mesmo dia do mês, um ano antes. None se indisponível."""
    ano = dia.year - 1
    cache = q.SAIDA / f"ano_anterior_{ano}{dia:%m%d}.txt"
    if cache.exists():
        return int(cache.read_text())
    url = ("https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/mensal/Brasil/"
           f"focos_mensal_br_{ano}{dia.month:02d}.csv")
    print("baixando o mês do ano anterior (arquivo grande, só na primeira vez)...")
    try:
        total = linhas = 0
        for b in pd.read_csv(url, chunksize=200_000, encoding_errors="replace",
                             storage_options={"User-Agent": "boletim-diario/1.0"}):
            b = b[(b["estado_id"] == q.UF_PARA) & (b["satelite"] == q.SATELITE)]
            linhas += len(b)
            total += int((pd.to_datetime(b["data_hora_gmt"]).dt.day <= dia.day).sum())
        if not linhas:
            return None
    except Exception as erro:
        print("aviso: sem comparação com o ano anterior:", erro)
        return None
    cache.write_text(str(total))
    return total

def previsao(hoje):
    cidades = [("Santarém", -2.44, -54.70), ("Alenquer", -1.94, -54.72), ("Monte Alegre", -2.00, -54.08),
               ("Óbidos", -1.88, -55.52), ("Oriximiná", -1.75, -55.86), ("Juruti", -2.15, -56.81),
               ("Itaituba", -4.28, -55.99)]
    dias = [hoje + timedelta(days=k) for k in range(3)]
    linhas = ""
    for nome, lat, lon in cidades:
        try:
            resp = requests.get("https://api.open-meteo.com/v1/forecast", timeout=20, params={
                "latitude": lat, "longitude": lon, "start_date": str(dias[0]), "end_date": str(dias[-1]),
                "daily": "temperature_2m_max,relative_humidity_2m_min,precipitation_sum",
                "timezone": "America/Santarem", "models": "ecmwf_ifs025"})
            resp.raise_for_status()
            d = resp.json()["daily"]
            linhas += f"<tr><td>{nome}</td>" + "".join(
                f"<td>{t:.0f} °C<br>umidade {u:.0f}%<br>chuva {q.num(c, 1)} mm</td>"
                for t, u, c in zip(d["temperature_2m_max"], d["relative_humidity_2m_min"], d["precipitation_sum"])) + "</tr>"
        except Exception as erro:
            print(f"aviso: sem previsão para {nome}:", erro)
    if not linhas:
        return ""
    cab = "".join(f"<th>{d:%d/%m}</th>" for d in dias)
    return ('<h3>Previsão do tempo</h3><div style="overflow-x:auto"><table><tr><th>Cidade</th>' + cab + "</tr>" + linhas +
            "</table></div><div>Máxima, umidade mínima e chuva. Modelo ECMWF, via Open-Meteo.</div>")

def comparacao(dia, atual):
    antes = ano_anterior(dia)
    if antes is None:
        return ""
    var = f" ({'+' if atual > antes else '−'}{q.num(abs(atual - antes) / antes * 100)}%)" if antes and atual != antes else ""
    return (f"<h3>Comparação com o ano anterior</h3><p>Do dia 1 ao dia {dia.day} de {q.MESES[dia.month - 1]}: "
            f"<b>{q.num(atual)}</b> focos em {dia.year} e <b>{q.num(antes)}</b> em {dia.year - 1}{var}.</p>")

def pagina(dia, focos, rk, r, hist):
    n, e = q.num, html.escape
    cards = "".join(f"<div><span>{t}</span><b>{n(r[k])}</b></div>" for t, k in (
        ("Focos no Pará", "focos_para"), ("Municípios com focos", "municipios_com_focos"),
        ("Baixo Amazonas", "focos_baixo_amazonas"), ("Santarém", "focos_santarem"), ("Acumulado do mês", "focos_mes")))
    top = rk.head(10)
    maior = max(top["focos"], default=1)
    linhas = "".join(f'<div class="m"><span>{e(m)}</span><p><i style="width:{v / maior * 80:.1f}%"></i>{n(v)}</p></div>'
                     for m, v in zip(top["municipio"], top["focos"])) or "<div>Nenhum foco detectado.</div>"
    tot = {d: None if c is None else int(c["focos"].sum()) for d, c in hist.items()}
    pico = max([v for v in tot.values() if v] or [1])
    barras = "".join(f'<div title="{d:%d/%m}: {"sem dados" if v is None else n(v)}"><small>{"s/d" if v is None else n(v)}</small>'
                     f'<i style="height:{(v or 0) / pico * 150:.0f}px"></i><small>{d:%d}</small></div>' for d, v in tot.items())
    frases = "".join(f"<li>{e(f)}</li>" for f in q.destaques(dia, focos, r, hist))
    css = """#qm{max-width:1162px;margin:auto;padding:24px 16px;color:#1F2A30;background:#fff;font:16px/1.5 system-ui,sans-serif;box-sizing:border-box}
#qm *{box-sizing:border-box}#qm h2{font-size:1.9rem;margin:0}#qm h3{font-size:1.05rem;margin:0 0 12px}
#qm .c{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px;margin:16px 0}
#qm .c>div{border:1px solid #dfe4e5;border-top:6px solid #C62828;border-radius:12px;padding:12px 16px}
#qm .c span{display:block;color:#5d666c;font-size:.85rem}#qm .c b{font-size:2.3rem;line-height:1.2}
#qm .cx{background:#f6f8f7;border:1px solid #dfe4e5;border-radius:12px;padding:20px;margin-bottom:16px;min-width:0}#qm .cx:empty{display:none}
#qm .g{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:16px}#qm svg{width:100%;height:auto}
#qm .m{display:flex;gap:8px;margin:10px 0;font-size:.9rem}#qm .m span{width:40%}#qm .m p{flex:1;margin:0;display:flex;align-items:center;gap:6px}#qm .m i{height:18px;background:#C62828}
#qm .d{display:flex;align-items:flex-end;gap:4px;overflow-x:auto;padding-bottom:8px}#qm .d div{flex:1 0 34px;text-align:center;white-space:nowrap}#qm .d i{display:block;background:#C62828}#qm .d small{font-size:.6rem;display:block}
#qm table{width:100%;border-collapse:collapse;font-size:.85rem;margin:0 0 8px;background:#fff}#qm th,#qm td{border:1px solid #dfe4e5;padding:8px;text-align:left}
#qm img{margin:0 auto}#qm footer{font-size:.8rem;color:#5d666c}"""
    return (f'<style>{css}</style><section id="qm"><h2>Queimadas no Pará</h2><div>Focos de calor em 24 horas, {dia:%d/%m/%Y}</div>'
            f'<div class="c">{cards}</div><div class="cx"><h3>Resumo do dia</h3><p>{e(q.texto_do_dia(dia, rk, r))}</p><ul>{frases}</ul></div>'
            f'<div class="g"><div class="cx"><h3>Onde foram detectados</h3>{mapa(focos)}</div><div class="cx"><h3>Municípios com mais focos</h3>{linhas}</div></div>'
            f'<div class="cx"><h3>Focos por dia no Pará</h3><div class="d">{barras}</div></div>'
            f'<div class="cx">{comparacao(dia, r["focos_mes"])}</div>'
            f'<div class="cx">{risco_pagina.trecho(dia)}</div>'
            f'<div class="cx">{previsao(datetime.now(q.FUSO).date())}</div>'
            f'<footer>Satélite {q.SATELITE} (VIIRS), Programa Queimadas do INPE. Malha municipal: IBGE. Elaboração: LAMBDA/UFOPA. '
            'Um foco é uma detecção por satélite e não representa automaticamente um incêndio confirmado.</footer></section>')

def main():
    hoje = datetime.now(q.FUSO).date()
    dia = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else hoje - timedelta(days=1)
    if dia >= hoje:
        sys.exit("o dia ainda não terminou")
    q.SAIDA.mkdir(exist_ok=True)
    try:
        focos = q.focos_do_dia(dia)
        rk, hist = q.contar(focos), q.historico(dia)
    except q.SemDados as erro:
        sys.exit(str(erro))
    r = {"focos_para": len(focos), "municipios_com_focos": len(rk),
         "focos_baixo_amazonas": int(rk.loc[rk["baixo_amazonas"] == "sim", "focos"].sum()),
         "focos_santarem": int(rk.loc[rk["municipio_id"] == q.SANTAREM, "focos"].sum()),
         "focos_mes": sum(int(c["focos"].sum()) for d, c in hist.items() if c is not None and d.month == dia.month)}
    bloco = pagina(dia, focos, rk, r, hist)
    (q.PASTA / "queimadas.html").write_text(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">' + bloco, encoding="utf-8")
    (q.PASTA / "para_elementor_queimadas.txt").write_text(bloco, encoding="utf-8")
    print("pronto")

if __name__ == "__main__":
    main()
