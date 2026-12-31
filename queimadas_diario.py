# -*- coding: utf-8 -*-
"""
Boletim diário de QUEIMADAS (focos de calor em 24 h) — LAMBDA/UFOPA
===================================================================
Para um dia completo:
  1. baixa o arquivo diário de focos do INPE (Programa Queimadas);
  2. separa o Pará e o satélite de referência NOAA-21 (VIIRS);
  3. conta os focos do estado, do Baixo Amazonas e de cada município;
  4. compara com o dia anterior e soma o mês (baixa uma vez cada dia e guarda a contagem);
  5. gera as imagens para o site (PNG), o boletim igual ao da Sala de Monitoramento (PDF completo e
     resumo, feitos pelo queimadas_sala.py) e as planilhas (CSV);
  6. com --publicar, cria o post em ibamaufopa.com.br (rascunho, se não disser outra coisa).

    pip install numpy pandas matplotlib requests pillow reportlab xarray netCDF4 tifffile imagecodecs
    python queimadas_diario.py                            # ontem, só gera os arquivos
    python queimadas_diario.py --data 2026-12-28
    python queimadas_diario.py --publicar                 # cria o post como rascunho
    python queimadas_diario.py --publicar --status publish

Os dados do INPE são abertos (sem chave). Para publicar: WP_USUARIO e WP_SENHA_APP.

Regras do boletim:
  - um satélite só: somar satélites conta o mesmo fogo mais de uma vez;
  - o INPE fecha o dia por volta das 09h05 do dia seguinte; antes disso o script não gera o boletim;
  - o INPE guarda o arquivo diário por cerca de 30 dias.
"""
import argparse
import html
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
from matplotlib.collections import LineCollection

import queimadas_sala

PASTA = Path(__file__).resolve().parent
SAIDA = PASTA / "saida_queimadas"
SITE = "https://ibamaufopa.com.br"
CATEGORIA_WP = 20                      # "Queimadas" no site
FUSO = timezone(timedelta(hours=-3))
TINTA, CINZA, VERMELHO = "#1F2A30", "#6B7378", "#C62828"

SATELITE = "NOAA-21"
UF_PARA = 15
URL_FOCOS = "https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/diario/Brasil/focos_diario_br_{:%Y%m%d}.csv"
IBGE = "https://servicodados.ibge.gov.br/api"
URL_NOMES = f"{IBGE}/v1/localidades/estados/15/municipios"
URL_MALHA = (f"{IBGE}/v3/malhas/estados/15?formato=application/vnd.geo+json"
             "&intrarregiao=municipio&qualidade=minima")
SANTAREM = 1506807
BAIXO_AMAZONAS = {   # mesorregião do IBGE: 15 municípios
    1500404, 1500503, 1501451, 1502855, 1503002, 1503903, 1504752, 1504802,
    1505106, 1505304, 1505650, 1505908, 1506005, 1506807, 1507979}
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]


# ------------------------------------------------------------------ dados
class SemDados(Exception):
    """O dia não tem arquivo, não fechou ou veio sem o satélite."""


def baixar(url):
    motivo = ""
    for tentativa in range(1, 5):
        try:
            r = requests.get(url, timeout=(20, 180))
            if r.status_code == 404:
                raise SemDados(f"arquivo não encontrado (o INPE guarda cerca de 30 dias): {url}")
            if r.ok:
                return r
            motivo = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            motivo = type(e).__name__
        time.sleep(5 * tentativa)
    raise SemDados(f"sem resposta de {url} ({motivo})")


def ibge(url, nome):
    """JSON do IBGE, guardado na pasta para não baixar todo dia."""
    arq = SAIDA / "ibge" / nome
    if not arq.exists():
        dados = baixar(url).json()
        arq.parent.mkdir(parents=True, exist_ok=True)
        arq.write_text(json.dumps(dados), encoding="utf-8")
    return json.loads(arq.read_text(encoding="utf-8"))


def focos_do_dia(dia):
    arq = PASTA / "cache" / "focos" / f"focos_diario_br_{dia:%Y%m%d}.csv"     # mesmo cache do PDF: baixa uma vez só
    if arq.exists() and arq.with_suffix(".fechado").exists():
        return separar(arq)
    r = baixar(URL_FOCOS.format(dia))
    fecha = datetime(dia.year, dia.month, dia.day, 11, 30, tzinfo=timezone.utc) + timedelta(days=1)
    try:
        atualizado = parsedate_to_datetime(r.headers["Last-Modified"])
    except (KeyError, TypeError, ValueError):
        raise SemDados("o INPE não informou a hora de atualização do arquivo; não dá para saber se o dia fechou")
    if atualizado < fecha:
        raise SemDados(f"o INPE ainda não fechou {dia:%d/%m/%Y} (última atualização: "
                       f"{atualizado.astimezone(FUSO):%d/%m %Hh%M}). Rode depois das 09h05 do dia seguinte.")
    arq.parent.mkdir(parents=True, exist_ok=True)
    arq.write_bytes(r.content)
    arq.with_suffix(".fechado").write_text(str(atualizado), encoding="utf-8")
    return separar(arq)


def separar(arq):
    """Focos do Pará vistos pelo satélite de referência."""
    d = pd.read_csv(arq)
    if d.empty:
        raise SemDados("o arquivo do INPE veio vazio")
    if not (d["satelite"] == SATELITE).any():   # nenhum foco no Brasil inteiro = falha do satélite, não zero
        raise SemDados(f"o arquivo do INPE não tem nenhum foco do {SATELITE} no Brasil: satélite sem dados neste dia")
    return d[(d["estado_id"] == UF_PARA) & (d["satelite"] == SATELITE)]


def contar(focos):
    nomes = {m["id"]: m["nome"] for m in ibge(URL_NOMES, "municipios_pa.json")}
    rk = focos.groupby("municipio_id").size().rename("focos").reset_index()
    rk["municipio"] = rk["municipio_id"].map(nomes).fillna("Não identificado")
    rk["baixo_amazonas"] = np.where(rk["municipio_id"].isin(BAIXO_AMAZONAS), "sim", "não")
    return rk.sort_values(["focos", "municipio"], ascending=[False, True]).reset_index(drop=True)


def contagem(dia):
    """Focos por município de um dia, guardados em saida_queimadas/dias. None se o dia não está disponível."""
    arq = SAIDA / "dias" / f"{dia:%Y%m%d}.csv"
    if not arq.exists():
        try:
            rk = contar(focos_do_dia(dia))
        except SemDados:
            return None
        arq.parent.mkdir(exist_ok=True)
        rk.to_csv(arq, index=False, encoding="utf-8")
    return pd.read_csv(arq, encoding="utf-8")


def historico(dia):
    """{dia: contagem ou None} do dia 1 do mês até o dia, com pelo menos 7 dias."""
    ini = min(dia.replace(day=1), dia - timedelta(days=6))
    dias = [ini + timedelta(days=k) for k in range((dia - ini).days + 1)]
    with ThreadPoolExecutor(4) as t:
        return dict(zip(dias, t.map(contagem, dias)))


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
def mapa(ax, focos):
    linhas = []
    for f in ibge(URL_MALHA, "malha_pa.json")["features"]:
        g = f["geometry"]
        for poli in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
            linhas += [np.asarray(anel)[:, :2] for anel in poli]
            ax.fill(*np.asarray(poli[0])[:, :2].T, color="#F3F4F1", lw=0)
    ax.add_collection(LineCollection(linhas, colors="#B9BFB8", linewidths=0.5))
    ax.scatter(focos["lon"], focos["lat"], s=9, color=VERMELHO, alpha=0.75, lw=0, zorder=3)
    ax.set_aspect("equal")
    ax.autoscale_view()
    ax.axis("off")
    ax.set_title("Onde foram detectados", loc="left", fontsize=12, color=TINTA, weight="bold")


def barras_municipios(ax, rk):
    ax.set_title("Municípios com mais focos", loc="left", fontsize=12, color=TINTA, weight="bold", pad=8)
    if rk.empty:
        ax.text(0, 0.5, "Nenhum foco detectado", fontsize=12, color=CINZA)
        ax.axis("off")
        return
    top = rk.head(10)
    ax.barh(range(len(top)), top["focos"], height=0.66, color=VERMELHO)
    for i, v in enumerate(top["focos"]):
        ax.text(v + top["focos"].max() * 0.015, i, num(v), va="center", fontsize=10.5, color=TINTA)
    ax.set_yticks(range(len(top)), top["municipio"], fontsize=10.5)
    ax.set(ylim=(9.6, -0.6), xlim=(0, top["focos"].max() * 1.12), xticks=[])
    limpar_eixo(ax)
    ax.spines["bottom"].set_visible(False)
    ax.tick_params(axis="y", colors=TINTA)


def rodape(fig):
    fig.text(0.05, 0.025, f"Focos de calor do satélite {SATELITE} (VIIRS), dia fechado pelo INPE (Programa Queimadas). "
             "Malha municipal: IBGE. Elaboração: LAMBDA/UFOPA.\n"
             "Um foco é uma detecção por satélite e não representa automaticamente um incêndio confirmado.",
             fontsize=8.5, color=CINZA, va="bottom")


def figura(dia, focos, rk, r):
    fig = plt.figure(figsize=(12, 7.2), facecolor="white")
    fig.text(0.05, 0.965, "QUEIMADAS NO PARÁ", fontsize=23, weight="bold", color=TINTA, va="top")
    fig.text(0.05, 0.905, f"Focos de calor em 24 horas  |  {dia:%d/%m/%Y}", fontsize=13, color=CINZA, va="top")
    por_logos(fig)
    for x, rot, v in ((0.05, "Focos no Pará", r["focos_para"]), (0.24, "Municípios com focos", r["municipios_com_focos"]),
                      (0.45, "Baixo Amazonas", r["focos_baixo_amazonas"]), (0.64, "Santarém", r["focos_santarem"]),
                      (0.79, f"Pará, {dia.replace(day=1):%d/%m} a {dia:%d/%m}", r["focos_mes"])):
        fig.text(x, 0.83, rot, fontsize=11.5, color=CINZA, va="top")
        fig.text(x, 0.79, num(v), fontsize=30, weight="bold", color=TINTA, va="top")
    mapa(fig.add_axes([0.05, 0.10, 0.48, 0.55]), focos)
    barras_municipios(fig.add_axes([0.70, 0.12, 0.26, 0.52]), rk)
    rodape(fig)
    return fig


def figura_mes(dia, hist, r):
    """Focos por dia no Pará."""
    fig = plt.figure(figsize=(12, 7.2), facecolor="white")
    fig.text(0.05, 0.965, "QUEIMADAS NO PARÁ: DIA A DIA", fontsize=21, weight="bold", color=TINTA, va="top")
    ini = min(hist)
    fig.text(0.05, 0.905, f"Focos de calor por dia, de {ini:%d/%m} a {dia:%d/%m/%Y}", fontsize=13, color=CINZA, va="top")
    por_logos(fig)
    ax = fig.add_axes([0.06, 0.16, 0.91, 0.64])
    tot = [np.nan if c is None else int(c["focos"].sum()) for c in hist.values()]
    topo = np.nanmax(tot) * 1.12 + 1
    ax.bar(range(len(tot)), tot, width=0.72, color=["#E3A6A6"] * (len(tot) - 1) + [VERMELHO])
    for i, v in enumerate(tot):
        ax.text(i, (0 if np.isnan(v) else v) + topo * 0.01, "s/d" if np.isnan(v) else num(v), ha="center", fontsize=8.5, color=TINTA)
    ax.set(xlim=(-0.6, len(tot) - 0.4), ylim=(0, topo))
    passo = 1 if len(tot) <= 10 else 3
    marcas = list(range(len(tot) - 1, -1, -passo))
    ax.set_xticks(marcas, [f"{list(hist)[i]:%d/%m}" for i in marcas])
    ax.yaxis.set_major_formatter(lambda v, _: num(v))
    ax.yaxis.grid(True, color="#E6E8E9", lw=0.8)
    ax.set_axisbelow(True)
    limpar_eixo(ax)
    rodape(fig)
    return fig


def destaques(dia, focos, r, hist):
    """Frases curtas, usadas no PDF e no post."""
    d, ontem = [], hist.get(dia - timedelta(days=1))
    if ontem is not None:
        n = int(ontem["focos"].sum())
        dif = len(focos) - n
        var = f", {'+' if dif > 0 else '−'}{num(abs(dif) / n * 100)}%" if n and dif else ""
        d.append(f"No dia anterior foram {num(n)} focos no Pará{var}.")
    falta = sum(c is None for x, c in hist.items() if x.month == dia.month)
    d.append(f"Acumulado de {MESES[dia.month - 1]} até o dia {dia.day}: {num(r['focos_mes'])} focos"
             + (f" ({falta} {'dia' if falta == 1 else 'dias'} sem dados)." if falta else "."))
    hora = pd.to_datetime(focos["data_hora_gmt"]).dt.hour
    mad = int((hora < 12).sum())            # UTC: madrugada ~04h–05h, tarde ~16h–17h
    d.append(f"Passagem da madrugada: {num(mad)} focos; passagem da tarde: {num(len(focos) - mad)}.")
    if len(focos):
        d.append(f"O Baixo Amazonas concentrou {num(r['focos_baixo_amazonas'] / len(focos) * 100)}% dos focos do estado.")
    return d


def texto_do_dia(dia, rk, r):
    quando = f"No dia {dia.day} de {MESES[dia.month - 1]} de {dia.year}"
    if rk.empty:
        return f"{quando}, o satélite {SATELITE} não detectou focos de calor no Pará."
    lista = [f"{m} ({num(n)})" for m, n in zip(rk["municipio"].head(4), rk["focos"].head(4))]
    lista = lista[0] if len(lista) == 1 else ", ".join(lista[:-1]) + " e " + lista[-1]
    pl = lambda n, um, varios: f"{num(n)} {um if n == 1 else varios}"
    return (f"{quando}, o Pará registrou {pl(r['focos_para'], 'foco', 'focos')} de calor em "
            f"{pl(r['municipios_com_focos'], 'município', 'municípios')}. Mais focos em: {lista}. "
            f"O Baixo Amazonas somou {pl(r['focos_baixo_amazonas'], 'foco', 'focos')} e Santarém, "
            f"{num(r['focos_santarem'])}. Dados do INPE, satélite {SATELITE}.")


# ------------------------------------------------------------------ principal
def main():
    p = argparse.ArgumentParser(description="Boletim diário de queimadas (focos em 24 h)")
    p.add_argument("--data", type=date.fromisoformat, help="dia AAAA-MM-DD (padrão: ontem)")
    p.add_argument("--publicar", action="store_true", help="cria o post no site")
    p.add_argument("--status", choices=["draft", "publish"], default="draft", help="draft = rascunho (padrão)")
    a = p.parse_args()

    hoje = datetime.now(FUSO).date()
    dia = a.data or hoje - timedelta(days=1)
    if dia >= hoje:
        sys.exit("o dia ainda não terminou")
    SAIDA.mkdir(exist_ok=True)
    try:
        focos = focos_do_dia(dia)
        rk = contar(focos)
        hist = historico(dia)
    except SemDados as e:
        sys.exit(str(e))
    r = {"data": f"{dia:%Y-%m-%d}", "focos_para": len(focos), "municipios_com_focos": len(rk),
         "focos_baixo_amazonas": int(rk.loc[rk["baixo_amazonas"] == "sim", "focos"].sum()),
         "focos_santarem": int(rk.loc[rk["municipio_id"] == SANTAREM, "focos"].sum()),
         "focos_mes": sum(int(c["focos"].sum()) for d, c in hist.items() if c is not None and d.month == dia.month)}
    texto = texto_do_dia(dia, rk, r)
    frases = destaques(dia, focos, r, hist)

    png = SAIDA / f"Queimadas_24h_Para_{dia:%Y-%m-%d}.png"
    pdf = SAIDA / f"Boletim_Queimadas_24h_{dia:%Y%m%d}.pdf"
    fig = figura(dia, focos, rk, r)
    fig.savefig(png, dpi=150)
    mes = figura_mes(dia, hist, r)
    png_mes = SAIDA / f"Queimadas_dia_a_dia_{dia:%Y-%m-%d}.png"
    mes.savefig(png_mes, dpi=150)
    queimadas_sala.gerar(dia, pdf, SAIDA / f"Boletim_Queimadas_24h_Resumo_{dia:%Y%m%d}.pdf")   # mesmo layout da Sala
    plt.close("all")
    rk[["municipio_id", "municipio", "baixo_amazonas", "focos"]].to_csv(
        SAIDA / f"municipios_{dia:%Y%m%d}.csv", sep=";", index=False, encoding="utf-8-sig")
    guardar_diario(SAIDA / "valores_diarios_queimadas.csv", r, ["data"])
    print(texto, *frases, sep="\n- ")
    print(f"arquivos em {SAIDA}")

    if a.publicar:
        print("post:", publicar(f"Boletim de Queimadas – {dia:%d/%m/%y}", f"boletim-de-queimadas-{dia:%d-%m-%y}",
                                texto, frases, [png, png_mes], pdf, CATEGORIA_WP, a.status))


if __name__ == "__main__":
    main()
