# -*- coding: utf-8 -*-
"""
Boletim diário de QUALIDADE DO AR (média de 24 h) — LAMBDA/UFOPA
================================================================
Para um dia completo (0h às 24h, hora de Santarém):
  1. baixa as medições de 15 min do sensor pela API da Aurassure;
  2. aplica a calibração do sensor feita pelo LAMBDA/UFOPA;
  3. calcula a média de 24 h de MP2,5 e MP10 e o IQAr (CONAMA 506/2024);
  4. compara com os 6 dias anteriores, com os níveis da CONAMA 518/2026 e com o valor da OMS;
  5. repete o cálculo nos outros sensores e põe todos num mapa;
  6. gera as imagens para o site (PNG), o boletim igual ao da Sala de Monitoramento (PDF, feito
     pelo boletim_sala.py) e as planilhas (CSV);
  7. com --publicar, cria o post em ibamaufopa.com.br (rascunho, se não disser outra coisa).

    pip install numpy pandas matplotlib requests pillow reportlab
    python qualidade_ar_diario.py                         # ontem, Santarém, só gera os arquivos
    python qualidade_ar_diario.py --data 2026-12-28
    python qualidade_ar_diario.py --completo              # PDF também com as páginas de focos de calor
    python qualidade_ar_diario.py --publicar              # cria o post como rascunho
    python qualidade_ar_diario.py --publicar --status publish

Chave da Aurassure: arquivo chave_aurassure.env ao lado deste script (ou variáveis de ambiente
AURASSURE_ACCESS_ID e AURASSURE_ACCESS_KEY). Para publicar: WP_USUARIO e WP_SENHA_APP.
Nunca escreva as chaves dentro deste arquivo nem publique o chave_aurassure.env.
"""
import argparse
import html
import json
import os
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

import boletim_sala

PASTA = Path(__file__).resolve().parent
SAIDA = PASTA / "saida_qualidade_ar"
SITE = "https://ibamaufopa.com.br"
CATEGORIA_WP = 10                      # "Qualidade-ar" no site
FUSO = timezone(timedelta(hours=-3))
COBERTURA_MIN = 0.75                   # abaixo disso (18 h) o dia não é publicado sem --forcar
TINTA, CINZA = "#1F2A30", "#6B7378"
# O hora a hora mostra o valor do sensor antes desta hora e o calibrado a partir dela.
# A média do dia e o IQAr usam a calibração em todas as horas, em qualquer data.
CALIBRADO_DESDE = pd.Timestamp("2026-12-28 13:00")
LIMITE_SENSOR = {"pm25": 700, "pm10": 1000}   # maior valor que o sensor registra (µg/m³)

# sensor: nome, id na Aurassure, latitude, longitude
SENSORES = {
    "santarem":    ("Santarém", 29067, -2.4431, -54.7083),
    "fazenda":     ("Fazenda Experimental", 48796, -2.6860, -54.5397),      # Santarém, zona rural
    "montealegre": ("Monte Alegre", 25248, -2.0078, -54.0692),
    "oriximina":   ("Oriximiná", 49434, -1.7656, -55.8661),
    "juruti":      ("Juruti", 48794, -2.1528, -56.0920),
    "itaituba":    ("Itaituba", 28463, -4.2761, -55.9836),
    "castanhal":   ("Castanhal", 40303, -1.2964, -47.9262),
    "humaita":     ("Humaitá", 48793, -7.5420, -63.0538),                   # Amazonas
}
NAO_CONFERIDOS = {"fazenda", "juruti"}   # outro modelo de fábrica: calibração ainda não conferida
URL_MALHA = ("https://servicodados.ibge.gov.br/api/v3/malhas/estados/15?formato=application/vnd.geo+json"
             "&intrarregiao=municipio&qualidade=minima")


class SemDados(Exception):
    """O sensor não tem medições no período ou a Aurassure não respondeu."""


def lugar(cidade):
    return f"{cidade} – {'AM' if cidade == 'Humaitá' else 'PA'}"

# ------------------------------------------------------------------ IQAr (CONAMA 506/2024)
PONTOS = {   # (concentração média de 24 h em µg/m³, índice)
    "pm25": [(0, 0), (15, 40), (50, 80), (75, 120), (125, 200), (300, 400)],
    "pm10": [(0, 0), (45, 40), (100, 80), (150, 120), (250, 200), (600, 400)],
}
EPISODIO = [(150, "Emergência"), (105, "Alerta"), (50, "Atenção")]   # CONAMA 518/2026, MP2,5 em 24 h
OMS_PM25 = 15                          # valor recomendado pela OMS para a média de 24 h (µg/m³)
PERIODOS = {"madrugada (0h–6h)": (0, 6), "manhã (6h–12h)": (6, 12), "tarde (12h–18h)": (12, 18), "noite (18h–24h)": (18, 24)}
NOME_POL = {"pm25": "MP2,5", "pm10": "MP10"}
CATEGORIAS = [(40, "Boa", "#4EA62C"), (80, "Moderada", "#F7D400"), (120, "Ruim", "#EC8924"),
              (200, "Muito ruim", "#CB0912"), (400, "Péssima", "#950060")]


def subindice(pol, c):
    """Índice de um poluente pela média de 24 h; acima do topo da escala vale 400."""
    if not np.isfinite(c):
        return np.nan
    x, y = zip(*PONTOS[pol])
    return float(np.interp(c, x, y))


def categoria(iqar):
    return next((nome, cor) for lim, nome, cor in CATEGORIAS if iqar <= lim)


# ------------------------------------------------------------------ Aurassure
API = "https://app.aurassure.com/-/api/iot-platform/v1.1.0"


def ler_chave():
    """Lê chave_aurassure.env (linhas NOME=valor); variáveis de ambiente já definidas têm preferência."""
    arq = PASTA / "chave_aurassure.env"
    if arq.exists():
        for linha in arq.read_text(encoding="utf-8-sig").splitlines():
            nome, sinal, valor = linha.partition("=")
            if sinal and nome.strip().startswith("AURASSURE_"):
                os.environ.setdefault(nome.strip(), valor.strip())


def baixar(sensor_id, ini, fim):
    """Medições de 15 min entre duas horas locais: pm25, pm10, ur e pc25."""
    ident, chave = os.environ.get("AURASSURE_ACCESS_ID"), os.environ.get("AURASSURE_ACCESS_KEY")
    if not (ident and chave):
        sys.exit("falta a chave da Aurassure: ponha o arquivo chave_aurassure.env ao lado do script (ver LEIA-ME)")
    url = (f"{API}/clients/{os.environ.get('AURASSURE_CLIENT_ID', 17429)}"
           f"/applications/{os.environ.get('AURASSURE_APP_ID', 16)}/things/data")
    corpo = {"data_type": "aggregate", "aggregation_period": 900,
             "parameters": ["pm2.5", "pm10", "humid", "pc2.5"], "parameter_attributes": ["value", "avg"],
             "things": [sensor_id], "from_time": int(ini.replace(tzinfo=FUSO).timestamp()),
             "upto_time": int(fim.replace(tzinfo=FUSO).timestamp())}
    motivo = ""
    for tentativa in range(1, 5):
        try:
            r = requests.post(url, json=corpo, timeout=90, headers={"Access-Id": ident, "Access-Key": chave})
            if r.status_code in (401, 403):
                sys.exit(f"a Aurassure recusou a chave (HTTP {r.status_code})")
            if r.ok and r.json().get("status") == "success":
                break
            motivo = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            motivo = type(e).__name__
        time.sleep(5 * tentativa)
    else:
        raise SemDados(f"a Aurassure não respondeu ({motivo})")

    def valor(p, k):
        x = p.get(k) or {}
        try:
            return float(x.get("avg", x.get("value")))
        except (TypeError, ValueError):
            return np.nan

    linhas = []
    for g in r.json().get("data") or []:
        p = g.get("parameter_values") or {}
        linhas.append({"t": datetime.fromtimestamp(int(g["time"]), FUSO).replace(tzinfo=None),
                       "pm25": valor(p, "pm2.5"), "pm10": valor(p, "pm10"),
                       "ur": valor(p, "humid"), "pc25": valor(p, "pc2.5")})
    if not linhas:
        raise SemDados("a Aurassure não tem medições deste sensor no período")
    return pd.DataFrame(linhas).drop_duplicates("t").set_index("t").sort_index()


# ------------------------------------------------------------------ calibração LAMBDA/UFOPA
def umidade_open_meteo(lat, lon, ini, fim):
    motivo = ""
    for tentativa in range(1, 5):
        try:
            r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
                "latitude": lat, "longitude": lon, "hourly": "relative_humidity_2m",
                "start_date": f"{ini:%Y-%m-%d}", "end_date": f"{fim:%Y-%m-%d}", "timezone": "America/Santarem"})
            r.raise_for_status()
            h = r.json()["hourly"]
            return pd.Series(h["relative_humidity_2m"], index=pd.to_datetime(h["time"]), dtype=float)
        except (requests.RequestException, KeyError, ValueError) as e:
            motivo = type(e).__name__
            time.sleep(3 * tentativa)
    print(f"aviso: umidade do Open-Meteo indisponível ({motivo}); horas sem umidade ficam sem valor", file=sys.stderr)
    return pd.Series(dtype=float)


def calibrar(d, lat, lon):
    """Médias horárias calibradas.
    MP2,5 = 3,289 · S^0,777 · (1 − 0,44·UR/100); MP10 recebe a mesma razão da hora.
    S = MP2,5 do sensor; nas medições que batem no teto de 700 do servidor, S vem da contagem pc2.5."""
    pm, pc = d["pm25"].where(d["pm25"] >= 0), d["pc25"]
    # fator MP2,5/pc2.5 estimado nos 3 últimos dias
    ok = (pm > 1) & (pm < 699) & (pc > 0) & (d.index >= d.index.max() - pd.Timedelta(days=3))
    s = pm.copy()
    corte = (pm >= 699) & (pc > 0)
    if ok.sum() >= 20:
        s[corte] = np.maximum(pm[corte], (pm[ok] / pc[ok]).median() * pc[corte])
    hora = d.index.floor("h")
    h = pd.DataFrame({"s": s.groupby(hora).mean(), "pm10": d["pm10"].where(d["pm10"] >= 0).groupby(hora).mean(),
                      "ur": d["ur"].where(d["ur"].between(35, 100)).groupby(hora).mean()})
    if h["ur"].isna().any():            # umidade do sensor ausente ou com defeito
        h["ur"] = h["ur"].fillna(umidade_open_meteo(lat, lon, h.index.min(), h.index.max()))
    h["pm25_sensor"], h["pm10_sensor"] = pm.groupby(hora).mean(), h["pm10"]
    h["pm25"] = 3.289 * h["s"] ** 0.777 * (1 - 0.44 * h["ur"] / 100)
    h["pm10"] = h["pm10"] * (h["pm25"] / h["s"]).where(h["s"] > 0)
    for p in PONTOS:                    # valor mostrado hora a hora
        h[f"{p}_hora"] = h[p].where(h.index >= CALIBRADO_DESDE, h[f"{p}_sensor"])
    return h[["pm25", "pm10", "pm25_hora", "pm10_hora"]]


def resumo_do_dia(h, dia):
    """24 linhas horárias do dia e os valores diários."""
    horas = h.reindex(pd.date_range(pd.Timestamp(dia), periods=24, freq="h"))
    r = {"data": f"{dia:%Y-%m-%d}", "horas_validas": int(horas["pm25"].notna().sum())}
    for p in PONTOS:
        r[f"{p}_24h"] = float(horas[p].mean())
        r[f"iqar_{p}"] = subindice(p, r[f"{p}_24h"])
    subs = {p: r[f"iqar_{p}"] for p in PONTOS if np.isfinite(r[f"iqar_{p}"])}
    if not subs:
        return horas, None
    dom = max(subs, key=subs.get)
    r.update(iqar=subs[dom], poluente=NOME_POL[dom], categoria=categoria(subs[dom])[0],
             pm25_max=float(horas["pm25_hora"].max()), hora_max=f"{horas['pm25_hora'].idxmax():%H}h",
             nivel_518=next((n for lim, n in EPISODIO if r["pm25_24h"] >= lim), "abaixo de Atenção"),
             vezes_oms=r["pm25_24h"] / OMS_PM25)
    medias = {n: horas["pm25_hora"].iloc[a:b].mean() for n, (a, b) in PERIODOS.items()}
    medias = {n: v for n, v in medias.items() if np.isfinite(v)}
    r["pior_periodo"] = max(medias, key=medias.get)
    return horas, r


def destaques(r, vespera):
    """Frases curtas, usadas no PDF e no post."""
    d = []
    if vespera and vespera["iqar"] >= 1:
        dif = r["iqar"] - vespera["iqar"]
        como = "igual ao" if abs(dif) < 1 else f"{num(abs(dif))} pontos {'acima' if dif > 0 else 'abaixo'} do"
        d.append(f"IQAr {como} dia anterior ({num(vespera['iqar'])}, {vespera['categoria']}).")
    d.append(f"Pior período do dia: {r['pior_periodo']}.")
    d.append(f"MP2,5 de 24 h equivale a {num(r['vezes_oms'], 1)} vezes o valor recomendado pela OMS ({OMS_PM25} µg/m³).")
    d.append(f"Nível de referência da CONAMA 518/2026 para o MP2,5: {r['nivel_518']}. "
             "A declaração de episódio cabe ao órgão ambiental do estado.")
    return d


# ------------------------------------------------------------------ figura: partes comuns
def num(v, casas=0):
    """Número no formato brasileiro: 1.234,5"""
    return f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def por_logos(fig, topo=0.975, alt=0.075):
    """Põe as logos da pasta logos/ no canto superior direito (sem a pasta, segue sem logo)."""
    x = 0.97
    for nome in ("logo_lambda.png", "logo_ufopa.png"):
        arq = PASTA / "logos" / nome
        if not arq.exists():
            continue
        img = plt.imread(arq)
        larg = alt * fig.get_figheight() / fig.get_figwidth() * img.shape[1] / img.shape[0]
        ax = fig.add_axes([x - larg, topo - alt, larg, alt])
        ax.imshow(img)
        ax.axis("off")
        x -= larg + 0.015


def limpar_eixo(ax):
    for lado in ("top", "right", "left"):
        ax.spines[lado].set_visible(False)
    ax.spines["bottom"].set_color("#BBBBBB")
    ax.tick_params(length=0, colors=CINZA)


# ------------------------------------------------------------------ WordPress
def publicar(titulo, slug, texto, destaques, pngs, pdf, categoria, status):
    """Envia as imagens e o PDF à biblioteca de mídia e cria o post no site. Devolve o link.
    Usuário e senha de aplicativo vêm de WP_USUARIO e WP_SENHA_APP."""
    usuario, senha = os.environ.get("WP_USUARIO"), os.environ.get("WP_SENHA_APP")
    if not (usuario and senha):
        sys.exit("para publicar, defina WP_USUARIO e WP_SENHA_APP (ver LEIA-ME)")
    api = SITE.rstrip("/") + "/wp-json/wp/v2"
    s = requests.Session()
    s.auth = (usuario, senha)
    s.headers["User-Agent"] = "boletim-diario/1.0"   # o firewall do site recusa a identificação padrão do Python (406)

    def pedir(metodo, rota, **kw):
        r = s.request(metodo, f"{api}/{rota}", timeout=120, **kw)
        if not r.ok:
            sys.exit(f"o site recusou {metodo} {rota}: HTTP {r.status_code} {r.text[:300]}")
        return r.json()

    ja = pedir("GET", "posts", params={"slug": slug, "status": "publish,draft,pending,future,private"})
    if ja:
        sys.exit(f"já existe um post deste dia ({ja[0]['status']}): {ja[0]['link']}\nnada foi enviado")

    def enviar(arq, tipo):
        return pedir("POST", "media", data=arq.read_bytes(), headers={
            "Content-Type": tipo, "Content-Disposition": f'attachment; filename="{arq.name}"'})

    imgs, doc = [enviar(png, "image/png") for png in pngs], enviar(pdf, "application/pdf")
    itens = "".join(f"<!-- wp:list-item --><li>{html.escape(d)}</li><!-- /wp:list-item -->" for d in destaques)
    figuras = "".join(
        f'<!-- wp:image {{"id":{i["id"]}}} --><figure class="wp-block-image">'
        f'<img src="{i["source_url"]}" alt="{html.escape(titulo)}" class="wp-image-{i["id"]}"/>'
        f'</figure><!-- /wp:image -->\n' for i in imgs)
    conteudo = (f'<!-- wp:paragraph --><p>{html.escape(texto)}</p><!-- /wp:paragraph -->\n'
                f'<!-- wp:list --><ul class="wp-block-list">{itens}</ul><!-- /wp:list -->\n{figuras}'
                f'<!-- wp:paragraph --><p><a href="{doc["source_url"]}">Veja o relatório completo aqui</a></p>'
                f'<!-- /wp:paragraph -->')
    post = pedir("POST", "posts", json={"title": titulo, "slug": slug, "content": conteudo, "excerpt": texto, "status": status,
                                        "categories": [categoria], "featured_media": imgs[0]["id"]})
    return post["link"]


def guardar_diario(arq, linha, chaves):
    """Acrescenta (ou substitui) a linha do dia na planilha acumulada."""
    novo = pd.DataFrame([linha])
    if arq.exists():
        velho = pd.read_csv(arq, sep=";", decimal=",", encoding="utf-8-sig")
        novo = pd.concat([velho, novo], ignore_index=True).drop_duplicates(chaves, keep="last").sort_values(chaves)
    novo.to_csv(arq, sep=";", decimal=",", index=False, encoding="utf-8-sig")


# ------------------------------------------------------------------ imagem e PDF
def barras_horarias(ax, horas, pol, media, titulo):
    """24 barras com a cor da classe; a linha da média só entra quando todas as horas são calibradas."""
    v = horas[f"{pol}_hora"].to_numpy(dtype=float)
    topo = np.nanmax(v) * 1.2 or 1
    calibrado = horas.index[0] >= CALIBRADO_DESDE
    ax.bar(range(24), v, width=0.84, color=[categoria(subindice(pol, x))[1] if np.isfinite(x) else "white" for x in v])
    alt = ax.get_position().height * ax.figure.get_figheight() * 72        # altura do eixo em pontos
    for i, x in enumerate(v):
        if not np.isfinite(x):
            continue
        dentro = x / topo * alt > 16
        claro = categoria(subindice(pol, x))[0] in ("Moderada", "Ruim")
        ax.annotate(num(x), (i, x), xytext=(0, -4 if dentro else 2), textcoords="offset points", ha="center",
                    va="top" if dentro else "bottom", fontsize=8.5, weight="bold",
                    color="white" if dentro and not claro else TINTA)
    no_limite = [i for i, x in enumerate(v) if x >= LIMITE_SENSOR[pol] - 0.5 and horas.index[i] < CALIBRADO_DESDE]
    if no_limite:
        a, b = no_limite[0], no_limite[-1]
        quando = f"às {a}h" if a == b else f"das {a}h às {b}h" if len(no_limite) == b - a + 1 else f"entre {a}h e {b}h"
        ax.text(min(max((a + b) / 2, 3.5), 20), max(v[no_limite]) + topo * 0.025, f"{num(LIMITE_SENSOR[pol])}, limite do sensor, {quando}",
                ha="center", fontsize=10, color=TINTA, weight="bold")
    if calibrado:
        ax.plot([-0.6, 23.5], [media, media], color=TINTA, lw=1.4, ls=(0, (5, 3)))
        ax.text(23.7, media, f"média\n{num(media)}", va="center", fontsize=10, color=TINTA, weight="bold")
    ax.set(xlim=(-0.6, 25.6 if calibrado else 23.6), ylim=(0, topo))
    ax.set_xticks([*range(0, 24, 3), 23], [f"{k}h" for k in [*range(0, 24, 3), 23]])
    ax.yaxis.grid(True, color="#E6E8E9", lw=0.8)
    ax.set_axisbelow(True)
    ax.set_title(titulo, loc="left", fontsize=12, color=TINTA, weight="bold", pad=10)
    limpar_eixo(ax)


def escala_iqar(ax, iqar):
    ini = 0
    for k, (lim, nome, cor) in enumerate(CATEGORIAS):   # faixas de mesma largura: rótulos legíveis
        ax.barh(0, 0.985, left=k, height=0.5, color=cor)
        ax.text(k + 0.49, 0.45, nome, ha="center", va="bottom", fontsize=10.5, color=TINTA)
        ax.text(k, -0.42, str(ini), ha="center", va="top", fontsize=9, color=CINZA)
        if ini <= iqar <= lim and (iqar > ini or k == 0):
            ax.plot(k + (iqar - ini) / (lim - ini) * 0.985, 0, "o", ms=13, mfc="white", mec=TINTA, mew=2.5)
        ini = lim
    ax.text(5, -0.42, "400", ha="center", va="top", fontsize=9, color=CINZA)
    ax.set(xlim=(-0.05, 5.05), ylim=(-0.9, 1.0))
    ax.axis("off")


def rodape(fig, r):
    dia = pd.Timestamp(r["data"])
    if dia >= CALIBRADO_DESDE:
        nota = ""
    elif dia + pd.Timedelta(days=1) <= CALIBRADO_DESDE:
        nota = "Hora a hora: valor do sensor. A média do dia e o índice usam a calibração em todas as horas.\n"
    else:
        nota = (f"Hora a hora: a calibração entra a partir das {CALIBRADO_DESDE.hour}h; a média do dia e o índice usam a "
                "calibração em todas as horas.\n")
    t = ("Média das 24 horas do dia (0h às 24h, hora de Santarém). IQAr conforme a Resolução CONAMA nº 506/2024.\n"
         f"{nota}Dados: Aurassure, com calibração do sensor feita pelo LAMBDA/UFOPA. Elaboração: LAMBDA/UFOPA.")
    if r["horas_validas"] < 24:
        t += f"\nDia com {r['horas_validas']} das 24 horas medidas."
    fig.text(0.05, 0.025, t, fontsize=8.5, color=CINZA, va="bottom")


def figura(cidade, dia, horas, r):
    fig = plt.figure(figsize=(12, 7.2), facecolor="white")
    nome, cor = categoria(r["iqar"])
    fig.text(0.05, 0.965, "QUALIDADE DO AR", fontsize=23, weight="bold", color=TINTA, va="top")
    fig.text(0.05, 0.905, f"{lugar(cidade)}  |  Média de 24 horas de {dia:%d/%m/%Y}", fontsize=13, color=CINZA, va="top")
    por_logos(fig)
    fig.patches.append(plt.Rectangle((0.05, 0.665), 0.008, 0.165, transform=fig.transFigure, color=cor))
    fig.text(0.07, 0.83, "IQAr do dia", fontsize=11.5, color=CINZA, va="top")
    fig.text(0.07, 0.79, num(r["iqar"]), fontsize=40, weight="bold", color=TINTA, va="top")
    fig.text(0.17, 0.767, nome, fontsize=20, weight="bold", color=TINTA, va="top")
    fig.text(0.07, 0.69, f"Poluente determinante: {r['poluente']}", fontsize=10.5, color=CINZA, va="top")
    for x, rot, v in ((0.42, "MP2,5 — média 24 h", r["pm25_24h"]), (0.62, "MP10 — média 24 h", r["pm10_24h"]),
                      (0.81, f"MP2,5 — maior hora ({r['hora_max']})", r["pm25_max"])):
        fig.text(x, 0.83, rot, fontsize=11, color=CINZA, va="top")
        fig.text(x, 0.785, num(v) if np.isfinite(v) else "—", fontsize=27, weight="bold", color=TINTA, va="top")
        fig.text(x, 0.707, "µg/m³", fontsize=10.5, color=CINZA, va="top")
    escala_iqar(fig.add_axes([0.05, 0.525, 0.9, 0.11]), r["iqar"])
    barras_horarias(fig.add_axes([0.05, 0.165, 0.92, 0.29]), horas, "pm25", r["pm25_24h"],
                    "MP2,5 hora a hora (µg/m³)")
    rodape(fig, r)
    return fig


def dia_em(chave, dia):
    """Resumo do dia em um sensor; None se não houver dados."""
    _, sensor_id, lat, lon = SENSORES[chave]
    ini = datetime.combine(dia, datetime.min.time())
    try:
        return resumo_do_dia(calibrar(baixar(sensor_id, ini - timedelta(days=2), ini + timedelta(days=1)), lat, lon), dia)[1]
    except SemDados as e:
        print(f"aviso: {SENSORES[chave][0]}: {e}", file=sys.stderr)
        return None


def malha_para():
    """Contornos municipais do Pará (IBGE), baixados uma vez. Sem internet para o IBGE, o mapa sai sem contorno."""
    arq = SAIDA / "malha_pa.json"
    try:
        if not arq.exists():
            r = requests.get(URL_MALHA, timeout=60)
            r.raise_for_status()
            arq.write_text(json.dumps(r.json()), encoding="utf-8")
        return json.loads(arq.read_text(encoding="utf-8"))["features"]
    except (requests.RequestException, ValueError) as e:
        print(f"aviso: malha do IBGE indisponível ({type(e).__name__})", file=sys.stderr)
        return []


def figura_sensores(dia, todos):
    """Mapa e lista com o IQAr do dia em todos os sensores (todos: {chave: resumo ou None})."""
    fig = plt.figure(figsize=(12, 7.2), facecolor="white")
    fig.text(0.05, 0.965, "QUALIDADE DO AR ONDE HÁ SENSORES", fontsize=21, weight="bold", color=TINTA, va="top")
    fig.text(0.05, 0.905, f"IQAr da média de 24 horas de {dia:%d/%m/%Y}", fontsize=13, color=CINZA, va="top")
    por_logos(fig)
    vale = {k: bool(v) and v["horas_validas"] >= 24 * COBERTURA_MIN for k, v in todos.items()}   # 18 h ou mais
    ordem = sorted(todos, key=lambda k: (not vale[k], todos[k] is None, -todos[k]["iqar"] if todos[k] else 0))
    cor = lambda k: categoria(todos[k]["iqar"])[1] if vale[k] else "#C9CDCF"

    ax = fig.add_axes([0.04, 0.17, 0.44, 0.65])
    for m in malha_para():
        g = m["geometry"]
        for poli in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
            ax.fill(*np.asarray(poli[0])[:, :2].T, fc="#F3F4F1", ec="#C9CEC8", lw=0.5)
    for n, k in enumerate(ordem, 1):
        _, _, lat, lon = SENSORES[k]
        if k == "humaita":                      # fica no Amazonas, fora do mapa do Pará
            continue
        dx, dy = {"santarem": (-0.25, -0.35), "fazenda": (0.4, -0.45), "juruti": (-0.35, -0.3)}.get(k, (0, 0))
        ax.plot([lon, lon + dx], [lat, lat + dy], color=TINTA, lw=0.8, zorder=3)
        ax.scatter(lon + dx, lat + dy, s=330, color=cor(k), ec="white", lw=1.5, zorder=4)
        ax.text(lon + dx, lat + dy, str(n), ha="center", va="center", fontsize=10.5, weight="bold", zorder=5,
                color=TINTA if not vale[k] or todos[k]["categoria"] in ("Moderada", "Ruim") else "white")
    ax.set_aspect("equal")
    ax.axis("off")

    ax = fig.add_axes([0.50, 0.17, 0.47, 0.65])
    ax.set(xlim=(0, 1), ylim=(len(ordem) - 0.4, -1))
    ax.axis("off")
    for x, c in ((0.73, "MP2,5"), (0.86, "MP10"), (1, "Horas")):
        ax.text(x, -0.75, c, fontsize=9.5, color=CINZA, ha="right")
    maior = max((v["iqar"] for k, v in todos.items() if vale[k]), default=1)
    for i, k in enumerate(ordem):
        r = todos[k]
        nome = SENSORES[k][0] + (" (AM)" if k == "humaita" else "") + (" *" if k in NAO_CONFERIDOS else "")
        ax.text(0, i - 0.2, f"{i + 1}. {nome}", fontsize=11, color=TINTA, weight="bold")
        if r is None:
            ax.text(0, i + 0.2, "sem valor neste dia", fontsize=10, color=CINZA, va="center")
            continue
        if not vale[k]:
            ax.text(0, i + 0.13, f"parcial: só {r['horas_validas']} h medidas, sem IQAr do dia", fontsize=10, color=CINZA, va="center")
        else:
            ax.barh(i + 0.13, 0.30 * r["iqar"] / maior, height=0.36, color=cor(k))
            ax.text(0.30 * r["iqar"] / maior + 0.012, i + 0.13, f"{num(r['iqar'])}  {r['categoria']}", fontsize=10.5,
                    color=TINTA, va="center")
        for x, v in ((0.73, r["pm25_24h"]), (0.86, r["pm10_24h"]), (1, r["horas_validas"])):
            ax.text(x, i + 0.13, num(v) if np.isfinite(v) else "—", fontsize=11, color=TINTA, ha="right", va="center")
    fig.text(0.05, 0.025, "MP2,5 e MP10: média das horas medidas no dia, em µg/m³. Com menos de 18 horas, o sensor não recebe IQAr. O número no mapa é o da lista; "
             "Humaitá fica no Amazonas, fora do mapa.\n* Sensor de outro modelo: calibração ainda não conferida.\n"
             "IQAr conforme a Resolução CONAMA nº 506/2024. Dados: Aurassure, com calibração do sensor feita pelo LAMBDA/UFOPA. "
             "Malha: IBGE. Elaboração: LAMBDA/UFOPA.", fontsize=8.5, color=CINZA, va="bottom")
    return fig


def figura_semana(cidade, dias):
    """IQAr diário dos últimos 7 dias (dias: lista de (data, resumo ou None))."""
    fig = plt.figure(figsize=(12, 7.2), facecolor="white")
    fig.text(0.05, 0.965, "QUALIDADE DO AR: ÚLTIMOS 7 DIAS", fontsize=21, weight="bold", color=TINTA, va="top")
    fig.text(0.05, 0.905, f"{lugar(cidade)}  |  IQAr da média de 24 horas de cada dia", fontsize=13, color=CINZA, va="top")
    por_logos(fig)
    ax = fig.add_axes([0.05, 0.36, 0.92, 0.43])
    topo = max(r["iqar"] for _, r in dias if r) * 1.25 + 5
    for i, (_, r) in enumerate(dias):
        if r:
            ax.bar(i, r["iqar"], width=0.62, color=categoria(r["iqar"])[1])
            ax.text(i, r["iqar"] + topo * 0.015, f"{num(r['iqar'])}\n{r['categoria']}", ha="center", fontsize=11, color=TINTA)
        else:
            ax.text(i, topo * 0.02, "sem dados", ha="center", fontsize=10, color=CINZA)
    ax.set(xlim=(-0.6, len(dias) - 0.4), ylim=(0, topo))
    ax.set_xticks(range(len(dias)), [f"{d:%d/%m}" for d, _ in dias], fontsize=11)
    ax.yaxis.grid(True, color="#E6E8E9", lw=0.8)
    ax.set_axisbelow(True)
    limpar_eixo(ax)
    ax = fig.add_axes([0.05, 0.13, 0.92, 0.15])
    ax.axis("off")
    cel = [[num(r[c]) if r and np.isfinite(r[c]) else "—" for _, r in dias] for c in ("pm25_24h", "pm10_24h", "horas_validas")]
    for y, rot, linha in zip((0.8, 0.45, 0.1), ("MP2,5 (µg/m³)", "MP10 (µg/m³)", "Horas medidas"), cel):
        ax.text(0, y + 0.17, rot, fontsize=8.5, color=CINZA)
        for i, v in enumerate(linha):
            ax.text((i + 0.6) / (len(dias) + 0.2), y, v, fontsize=11, color=TINTA, ha="center", transform=ax.transAxes)
    fig.text(0.05, 0.025, "IQAr conforme a Resolução CONAMA nº 506/2024. Dados: Aurassure, com calibração do sensor feita pelo "
             "LAMBDA/UFOPA. Elaboração: LAMBDA/UFOPA.", fontsize=8.5, color=CINZA, va="bottom")
    return fig


def texto_do_dia(cidade, dia, r):
    no_limite = pd.Timestamp(dia) < CALIBRADO_DESDE and r["pm25_max"] >= LIMITE_SENSOR["pm25"] - 0.5
    pico = (f"e o hora a hora chegou a {num(r['pm25_max'])} µg/m³, limite do sensor, a partir das {r['hora_max']}" if no_limite
            else f"com a maior média horária às {r['hora_max']} ({num(r['pm25_max'])} µg/m³)")
    return (f"Em {dia:%d/%m/%Y}, a qualidade do ar em {cidade} foi classificada como {r['categoria'].upper()}, com IQAr "
            f"{num(r['iqar'])} na média de 24 horas e {r['poluente']} como poluente determinante. A média de MP2,5 foi de "
            f"{num(r['pm25_24h'])} µg/m³, {pico}.")


# ------------------------------------------------------------------ principal
def main():
    p = argparse.ArgumentParser(description="Boletim diário de qualidade do ar (média de 24 h)")
    p.add_argument("--data", type=date.fromisoformat, help="dia AAAA-MM-DD (padrão: ontem)")
    p.add_argument("--cidade", choices=sorted(SENSORES), default="santarem")
    p.add_argument("--completo", action="store_true", help="PDF com as páginas de focos de calor, como na Sala")
    p.add_argument("--publicar", action="store_true", help="cria o post no site")
    p.add_argument("--status", choices=["draft", "publish"], default="draft", help="draft = rascunho (padrão)")
    p.add_argument("--forcar", action="store_true", help="publica mesmo com menos de 18 horas medidas")
    a = p.parse_args()
    ler_chave()

    hoje = datetime.now(FUSO).date()
    dia = a.data or hoje - timedelta(days=1)
    if dia >= hoje:
        sys.exit("o dia ainda não terminou: a média de 24 h só existe para dias completos")
    cidade, sensor_id, lat, lon = SENSORES[a.cidade]
    inicio = datetime.combine(dia, datetime.min.time())
    try:
        h = calibrar(baixar(sensor_id, inicio - timedelta(days=6), inicio + timedelta(days=1)), lat, lon)
    except SemDados as e:
        sys.exit(f"{cidade}: {e}")
    horas, r = resumo_do_dia(h, dia)
    if r is None:
        sys.exit(f"sem medições válidas em {dia:%d/%m/%Y}")
    dias = [(d, resumo_do_dia(h, d)[1]) for d in (dia - timedelta(days=k) for k in range(6, -1, -1))]
    frases = destaques(r, dias[-2][1])
    outros = [k for k in SENSORES if k != a.cidade]
    with ThreadPoolExecutor(3) as t:
        todos = dict(zip(outros, t.map(lambda k: dia_em(k, dia), outros)))
    todos[a.cidade] = r
    if a.cidade in NAO_CONFERIDOS:
        frases.append("Sensor de outro modelo: calibração ainda não conferida.")

    SAIDA.mkdir(exist_ok=True)
    slug = unicodedata.normalize("NFD", cidade).encode("ascii", "ignore").decode().replace(" ", "_")
    png = SAIDA / f"IQAr_24h_{slug}_{dia:%Y-%m-%d}.png"
    pdf = SAIDA / f"Boletim_Qualidade_Ar_24h_{slug}_{dia:%Y%m%d}.pdf"
    fig = figura(cidade, dia, horas, r)
    fig.savefig(png, dpi=150)
    semana = figura_semana(cidade, dias)
    png7 = SAIDA / f"IQAr_7dias_{slug}_{dia:%Y-%m-%d}.png"
    semana.savefig(png7, dpi=150)
    sensores = figura_sensores(dia, todos)
    png_sens = SAIDA / f"IQAr_24h_todos_os_sensores_{dia:%Y-%m-%d}.png"
    sensores.savefig(png_sens, dpi=150)
    boletim_sala.gerar(slug, dia, pdf, com_focos=a.completo)          # mesmo layout da Sala de Monitoramento
    plt.close("all")
    horas.round(1).rename_axis("hora").to_csv(SAIDA / f"horario_{slug}_{dia:%Y%m%d}.csv", sep=";", decimal=",",
                                              encoding="utf-8-sig")
    for k, v in todos.items():
        if v:
            linha = {"data": v["data"], "cidade": SENSORES[k][0],
                     **{c: round(x, 1) if isinstance(x, float) else x for c, x in v.items() if c != "data"}}
            guardar_diario(SAIDA / "valores_diarios_qualidade_ar.csv", linha, ["data", "cidade"])
    texto = texto_do_dia(cidade, dia, r)
    print(texto, *frases, sep="\n- ")
    print(f"horas medidas: {r['horas_validas']}/24\narquivos em {SAIDA}")

    if a.publicar:
        if r["horas_validas"] < 24 * COBERTURA_MIN and not a.forcar:
            sys.exit("menos de 18 horas medidas: não publicado (use --forcar para publicar assim mesmo)")
        extra, s_extra = ("", "") if a.cidade == "santarem" else (f" – {cidade}", f"-{a.cidade}")
        print("post:", publicar(f"Boletim de Qualidade do Ar (24 h){extra} – {dia:%d/%m/%y}",
                                f"boletim-de-qualidade-do-ar-24h{s_extra}-{dia:%d-%m-%y}", texto, frases,
                                [png, png_sens, png7], pdf, CATEGORIA_WP, a.status))


if __name__ == "__main__":
    main()
