# -*- coding: utf-8 -*-
"""Trecho de risco de fogo da página. Usa risco_fogo.py sem precisar do boletim_sala.py."""
import base64, io, logging, sys, types
from datetime import timedelta
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import queimadas_diario as q

try:
    import boletim_sala
except ModuleNotFoundError:
    bq = types.ModuleType("boletim_sala")
    bq.PASTA_CACHE, bq.log, bq.plt = q.PASTA / "cache", logging.getLogger("risco"), plt
    sys.modules["boletim_sala"] = bq
import risco_fogo as rf

def _trecho(ref):
    obs = rf.observado(ref)
    if obs is None:
        print("aviso: risco de fogo observado indisponível")
        return ""
    lo, la, grade = obs
    aneis = {}
    for f in q.ibge(q.URL_MALHA, "malha_pa.json")["features"]:
        g = f["geometry"]
        polis = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        cod = int(f.get("properties", {}).get("codarea", 0))
        aneis[cod] = [np.asarray(p[0], float)[:, :2] for p in polis]
    para = rf.mascara(lo, la, [a for v in aneis.values() for a in v])

    fig, ax = plt.subplots(figsize=(7, 7), dpi=110)
    ax.imshow(np.where(para, grade, np.nan), origin="lower", extent=[lo[0], lo[-1], la[0], la[-1]],
              cmap=rf.CMAP, norm=rf.NORM, interpolation="nearest")
    for v in aneis.values():
        for a in v:
            ax.plot(a[:, 0], a[:, 1], color="#555", lw=0.3)
    ax.set(xlim=(-59, -46), ylim=(-10, 2.8))
    ax.axis("off")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    img = base64.b64encode(buf.getvalue()).decode()

    dias = [(ref, obs, "observado")]
    for k in (1, 2, 3):
        d = ref + timedelta(days=k)
        dado, tipo = rf.dia_seguinte(d)
        dias.append((d, dado, tipo))
    nomes = {m["id"]: m["nome"] for m in q.ibge(q.URL_NOMES, "municipios_pa.json")}

    def pct(dado, m):
        if dado is None or dado[2].shape != m.shape:
            return "—"
        v = rf.frac_alto(dado[2], m)
        return "—" if np.isnan(v) else f"{v:.0f}%"

    linhas = []
    for cod in q.BAIXO_AMAZONAS:
        m = rf.mascara(lo, la, aneis.get(cod, []))
        ordem = np.nan_to_num(rf.frac_alto(grade, m))
        linhas.append((ordem, "<tr><td>" + nomes.get(cod, str(cod)) + "</td>" +
                       "".join(f"<td>{pct(dado, m)}</td>" for _, dado, _ in dias) + "</tr>"))
    linhas.sort(key=lambda x: -x[0])
    cab = "".join(f"<th>{d:%d/%m}<br>{tipo or 'indisponível'}</th>" for d, _, tipo in dias)
    legenda = " ".join(f'<span style="white-space:nowrap;margin-right:12px"><i style="display:inline-block;width:12px;height:12px;background:{c}"></i> {n}</span>'
                       for c, n in zip(rf.CORES, rf.CLASSES))
    return (f'<h3>Risco de fogo em {ref:%d/%m/%Y}</h3><img alt="Mapa do risco de fogo no Pará" '
            f'style="display:block;width:100%;max-width:640px;height:auto" src="data:image/png;base64,{img}"><div>{legenda}</div>'
            '<h3>Baixo Amazonas: área em risco alto ou crítico</h3><div style="overflow-x:auto"><table><tr><th>Município</th>'
            + cab + "</tr>" + "".join(x[1] for x in linhas) + "</table></div><div>Fonte: INPE, modelo de Risco de Fogo 2.2.</div>")

def trecho(ref):
    """Se o risco de fogo falhar, o resto da página continua saindo."""
    try:
        return _trecho(ref)
    except Exception as erro:
        print("AVISO: página gerada SEM o risco de fogo:", erro)
        return ""
