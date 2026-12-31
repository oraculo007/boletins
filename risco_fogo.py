# -*- coding: utf-8 -*-
"""
Risco de Fogo do INPE (modelo RF 2.2, grade 0,01°) para o boletim de queimadas.

  - observado: NetCDF diário  .../riscofogo_meteorologia/observado/risco_fogo/INPE_FireRiskModel_2.2_FireRisk_AAAAMMDD.nc
  - previsto:  GeoTIFF RF.PREV.T0..T3 (hoje e os 3 dias seguintes; só a rodada mais recente fica no servidor)

Guarda só o recorte do Pará (cache/risco/*.npz), então cada arquivo é baixado uma vez.
Classes do INPE: Mínimo < 0,15 ≤ Baixo < 0,4 ≤ Médio < 0,7 ≤ Alto < 0,95 ≤ Crítico.
"""

import re
from datetime import date, datetime, timedelta

import numpy as np
import requests
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.patches import Patch
from matplotlib.path import Path as MPath

import boletim_sala as bq
from boletim_sala import log, plt

URL = "https://dataserver-coids.inpe.br/queimadas/queimadas/riscofogo_meteorologia"
URL_OBS = URL + "/observado/risco_fogo/INPE_FireRiskModel_2.2_FireRisk_{d:%Y%m%d}.nc"
URL_PREV = URL + "/previsto/risco_fogo/RF.PREV.T{k}.tif"

CAIXA = (-59.3, -45.7, -10.3, 3.0)           # lon0, lon1, lat0, lat1 (Pará com folga)
LIMITES = [0, 0.15, 0.4, 0.7, 0.95, 1.0001]
CLASSES = ["Mínimo", "Baixo", "Médio", "Alto", "Crítico"]
CORES = ["#BFD9EE", "#7CC56A", "#F3DE45", "#F39A2B", "#D7191C"]
CMAP = ListedColormap(CORES)
NORM = BoundaryNorm(LIMITES, CMAP.N)


def pasta_cache():
    p = bq.PASTA_CACHE / "risco"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _recorte(lon, lat, arr):
    lon0, lon1, lat0, lat1 = CAIXA
    i = (lat >= lat0) & (lat <= lat1)
    j = (lon >= lon0) & (lon <= lon1)
    sub = arr[np.ix_(i, j)].astype("float32")
    la, lo = lat[i], lon[j]
    if la[0] > la[-1]:                       # deixa a latitude crescente
        la, sub = la[::-1], sub[::-1]
    sub[(sub < 0) | (sub > 1.5)] = np.nan
    return lo, la, sub


def _salvar(arq, lo, la, sub):
    np.savez_compressed(arq, lon=lo, lat=la, rf=sub)


def _ler(arq):
    z = np.load(arq)
    return z["lon"], z["lat"], z["rf"]


def observado(d):
    """(lon, lat, rf) observado no dia d, ou None."""
    arq = pasta_cache() / f"rf_obs_{d:%Y%m%d}.npz"
    if arq.exists():
        return _ler(arq)
    import xarray as xr
    tmp = pasta_cache() / f"_tmp_{d:%Y%m%d}.nc"
    try:
        r = requests.get(URL_OBS.format(d=d), timeout=(20, 300), headers={"User-Agent": "boletim-diario/1.0"})
        if r.status_code != 200:
            return None
        tmp.write_bytes(r.content)
        with xr.open_dataset(tmp) as ds:
            v = ds["rf"].isel(time=0)
            lo, la, sub = _recorte(ds["lon"].values, ds["lat"].values, v.values)
    except Exception as e:                    # noqa: BLE001
        log.warning("Risco de fogo observado de %s indisponível (%s)", d, e)
        return None
    finally:
        tmp.unlink(missing_ok=True)
    _salvar(arq, lo, la, sub)
    return lo, la, sub


def atualizar_previsao():
    """Baixa T0..T3 da rodada atual e guarda cada dia como rf_prev_AAAAMMDD.npz (data tirada do metadado)."""
    import tifffile
    for k in range(4):
        tmp = pasta_cache() / f"_RF.PREV.T{k}.tif"
        try:
            r = requests.get(URL_PREV.format(k=k), timeout=(20, 300), headers={"User-Agent": "boletim-diario/1.0"})
            r.raise_for_status()
            tmp.write_bytes(r.content)
            with tifffile.TiffFile(tmp) as t:
                pag = t.pages[0]
                meta = str(pag.tags["GDAL_METADATA"].value)
                m = re.search(r"previsto para o dia (\d{8})", meta)
                if not m:
                    continue
                dia = datetime.strptime(m.group(1), "%Y%m%d").date()
                arq = pasta_cache() / f"rf_prev_{dia:%Y%m%d}.npz"
                escala = pag.tags["ModelPixelScaleTag"].value
                tie = pag.tags["ModelTiepointTag"].value
                a = pag.asarray()
            ny, nx = a.shape
            lon = tie[3] + (np.arange(nx) + 0.5) * escala[0]
            lat = tie[4] - (np.arange(ny) + 0.5) * escala[1]
            _salvar(arq, *_recorte(lon, lat, a))
        except Exception as e:                # noqa: BLE001
            log.warning("Risco de fogo previsto T%d indisponível (%s)", k, e)
        finally:
            tmp.unlink(missing_ok=True)


def previsto(d):
    arq = pasta_cache() / f"rf_prev_{d:%Y%m%d}.npz"
    return _ler(arq) if arq.exists() else None


def dia_seguinte(d, buscar_previsao=True):
    """Risco para d: previsão do INPE se houver; senão o observado (refazendo edições antigas)."""
    p = previsto(d)
    if p is None and buscar_previsao and d >= date.today():
        atualizar_previsao()
        p = previsto(d)
    if p is not None:
        return p, "previsto"
    o = observado(d) if d < date.today() else None
    return (o, "observado") if o is not None else (None, None)


# ------------------------------------------------------------
# Máscaras
# ------------------------------------------------------------

def mascara(lo, la, aneis):
    X, Y = np.meshgrid(lo, la)
    pts = np.column_stack([X.ravel(), Y.ravel()])
    m = np.zeros(len(pts), bool)
    for anel in aneis:
        bb = (pts[:, 0] >= anel[:, 0].min()) & (pts[:, 0] <= anel[:, 0].max()) \
            & (pts[:, 1] >= anel[:, 1].min()) & (pts[:, 1] <= anel[:, 1].max())
        if bb.any():
            m[bb] |= MPath(anel).contains_points(pts[bb])
    return m.reshape(X.shape)


def amostrar(lo, la, rf, lons, lats):
    j = np.clip(np.searchsorted(lo, lons), 0, len(lo) - 1)
    i = np.clip(np.searchsorted(la, lats), 0, len(la) - 1)
    return rf[i, j]


def frac_alto(rf, m):
    v = rf[m]
    v = v[np.isfinite(v)]
    return float((v >= 0.7).mean() * 100) if v.size else np.nan


# ------------------------------------------------------------
# Figuras
# ------------------------------------------------------------

def _contornos(ax, malha, uf, ids_ba=None, lw=0.25):
    from queimadas_sala import aneis_municipio
    for cod, anel in aneis_municipio(malha):
        dentro = ids_ba is not None and cod in ids_ba
        ax.plot(anel[:, 0], anel[:, 1], color="#333333" if not dentro else "black",
                lw=lw * (2.2 if dentro else 1), alpha=0.7, zorder=3)
    for anel in bq.contornos(uf):
        ax.plot(anel[:, 0], anel[:, 1], color="black", lw=1.2, zorder=4)


def _eixo(ax, caixa, rotulos=True):
    ax.set_xlim(caixa[0], caixa[1])
    ax.set_ylim(caixa[2], caixa[3])
    ax.set_aspect("equal")
    ax.set_facecolor("#E9E9E9")
    ax.tick_params(labelsize=7.5)
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{abs(v):.0f}°{'W' if v < 0 else 'E'}"))
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"{abs(v):.0f}°{'S' if v < 0 else 'N'}"))
    if not rotulos:
        ax.set_xticklabels([])
        ax.set_yticklabels([])


def figura_para(obs, seguintes, ref, focos_dia, malha, uf, ids_ba, m_para, arq):
    """(a) risco observado no dia de referência com os focos; (b)-(d) variação nos 3 dias seguintes."""
    lo, la, rf = obs
    ext = [lo[0], lo[-1], la[0], la[-1]]
    caixa = (-59.0, -46.0, -10.0, 2.8)
    fig, eixos = plt.subplots(2, 2, figsize=(12, 12.4), dpi=170)
    ax = eixos[0, 0]
    ax.imshow(np.where(m_para, rf, np.nan), origin="lower", extent=ext, cmap=CMAP, norm=NORM,
              interpolation="nearest", zorder=1)
    _contornos(ax, malha, uf, ids_ba)
    if len(focos_dia):
        ax.scatter(focos_dia["lon"], focos_dia["lat"], s=7, c="black", zorder=5, label="Focos de calor")
        ax.legend(loc="lower left", fontsize=8, framealpha=0.9)
    _eixo(ax, caixa)
    ax.set_title(f"(a) Risco de fogo observado – {ref:%d/%m/%Y}", fontsize=11.5, fontweight="bold")
    fig.legend(handles=[Patch(color=c, label=n) for c, n in zip(CORES, CLASSES)], loc="upper center",
               bbox_to_anchor=(0.27, 0.515), ncol=5, fontsize=8.5, frameon=False)

    norm = plt.Normalize(-0.3, 0.3)
    im = None
    for k, (ax, (d, dado, tipo)) in enumerate(zip([eixos[0, 1], eixos[1, 0], eixos[1, 1]], seguintes)):
        _eixo(ax, caixa)
        if dado is None:
            ax.text(0.5, 0.5, "Indisponível", transform=ax.transAxes, ha="center")
            continue
        dif = dado[2] - rf
        im = ax.imshow(np.where(m_para, dif, np.nan), origin="lower", extent=ext, cmap="RdBu_r", norm=norm,
                       interpolation="nearest", zorder=1)
        _contornos(ax, malha, uf, ids_ba)
        ax.set_title(f"({'bcd'[k]}) Variação {tipo}: {d:%d/%m} − {ref:%d/%m}", fontsize=11.5, fontweight="bold")
    if im is not None:
        cax = fig.add_axes([0.25, 0.035, 0.5, 0.012])
        cb = fig.colorbar(im, cax=cax, orientation="horizontal", extend="both")
        cb.set_label("Variação do risco de fogo (vermelho: aumenta; azul: diminui)", fontsize=9)
        cb.ax.tick_params(labelsize=8)
    fig.subplots_adjust(left=0.05, right=0.98, top=0.96, bottom=0.08, hspace=0.22, wspace=0.12)
    fig.savefig(arq, facecolor="white")
    plt.close(fig)


def figura_baixo_amazonas(obs, seguintes, ref, focos_dia, malha, uf, ids_ba, nomes, m_ba, arq):
    """Classes de risco no Baixo Amazonas: observado no dia de referência e nos 3 dias seguintes."""
    from queimadas_sala import aneis_municipio, enquadrar
    aneis = [a for _, a in aneis_municipio(malha, ids_ba)]
    lon0, lon1, lat0, lat1 = enquadrar(aneis, margem=0.02)
    caixa = (lon0, lon1, lat0, lat1)
    lo, la, _ = obs
    ext = [lo[0], lo[-1], la[0], la[-1]]
    paineis = [(ref, obs, "observado")] + list(seguintes)
    fig, eixos = plt.subplots(1, 4, figsize=(16, 5.2), dpi=170)
    for ax, (d, dado, tipo) in zip(eixos, paineis):
        _eixo(ax, caixa, rotulos=False)
        if dado is None:
            ax.text(0.5, 0.5, "Indisponível", transform=ax.transAxes, ha="center")
            continue
        ax.imshow(np.where(m_ba, dado[2], np.nan), origin="lower", extent=ext, cmap=CMAP, norm=NORM,
                  interpolation="nearest", zorder=1)
        for _, anel in aneis_municipio(malha, ids_ba):
            ax.plot(anel[:, 0], anel[:, 1], color="black", lw=0.6, zorder=3)
        if d == ref and len(focos_dia):
            f = focos_dia[focos_dia["municipio_id"].isin(ids_ba)]
            ax.scatter(f["lon"], f["lat"], s=6, c="black", zorder=5)
        ax.set_title(f"{d:%d/%m} ({tipo})", fontsize=11, fontweight="bold")
    for cod, anel in aneis_municipio(malha, ids_ba):
        if len(anel) > 200:
            eixos[0].text(anel[:, 0].mean(), anel[:, 1].mean(), nomes.get(cod, ""), fontsize=6, ha="center",
                          va="center", zorder=6, bbox=dict(boxstyle="round,pad=0.1", fc="white", ec="none", alpha=0.6))
    fig.legend(handles=[Patch(color=c, label=n) for c, n in zip(CORES, CLASSES)]
               + [plt.Line2D([], [], marker="o", ls="", color="black", ms=3, label="Focos do dia")],
               loc="lower center", ncol=6, fontsize=9, frameon=False)
    fig.subplots_adjust(left=0.01, right=0.99, top=0.92, bottom=0.1, wspace=0.04)
    fig.savefig(arq, facecolor="white")
    plt.close(fig)


# ------------------------------------------------------------
# Tudo junto para o boletim
# ------------------------------------------------------------

def analisar(ref, focos_dia, malha, uf, ids_ba, nomes, pasta_figs):
    from queimadas_sala import aneis_municipio
    obs = observado(ref)
    if obs is None:
        return None
    lo, la, rf = obs
    m_para = mascara(lo, la, list(bq.contornos(uf)))
    m_ba = mascara(lo, la, [a for _, a in aneis_municipio(malha, ids_ba)])
    seguintes = []
    for k in (1, 2, 3):
        d = ref + timedelta(days=k)
        dado, tipo = dia_seguinte(d)
        seguintes.append((d, dado, tipo))

    figs = {"risco_para": pasta_figs / "risco_para.png", "risco_ba": pasta_figs / "risco_ba.png"}
    figura_para(obs, seguintes, ref, focos_dia, malha, uf, ids_ba, m_para, figs["risco_para"])
    figura_baixo_amazonas(obs, seguintes, ref, focos_dia, malha, uf, ids_ba, nomes, m_ba, figs["risco_ba"])

    # tabela por município do Baixo Amazonas: % da área em risco alto ou crítico
    tabela = []
    for cod in sorted(ids_ba, key=lambda c: nomes.get(c, "")):
        m = mascara(lo, la, [a for _, a in aneis_municipio(malha, {cod})])
        linha = [nomes.get(cod, str(cod)), frac_alto(rf, m)]
        linha += [frac_alto(dado[2], m) if dado is not None else np.nan for _, dado, _ in seguintes]
        tabela.append(linha)
    tabela.sort(key=lambda x: -np.nan_to_num(x[1]))

    em_risco = None
    if len(focos_dia):
        v = amostrar(lo, la, rf, focos_dia["lon"].to_numpy(float), focos_dia["lat"].to_numpy(float))
        em_risco = float(np.nanmean(v >= 0.7) * 100)
    return {
        "figs": figs, "seguintes": [(d, t) for d, _, t in seguintes], "tabela": tabela,
        "para_alto": frac_alto(rf, m_para), "ba_alto": frac_alto(rf, m_ba),
        "para_alto_seg": [frac_alto(dado[2], m_para) if dado is not None else np.nan for _, dado, _ in seguintes],
        "ba_alto_seg": [frac_alto(dado[2], m_ba) if dado is not None else np.nan for _, dado, _ in seguintes],
        "focos_em_risco": em_risco,
    }
