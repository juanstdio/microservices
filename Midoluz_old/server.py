#!/usr/bin/env python3
"""
Monitoreo Eléctrico Argentino - old server unificado (visible en old.midoluz.com.ar)

Rutas:
  /                    -> Nacional
  /gba                 -> GBA / Provincia (OCEBA)
  /chart/nacional.png  -> gráfico nacional (en memoria)
  /chart/gba.png       -> gráfico GBA (en memoria)
  /health              -> estado simple

Un hilo en segundo plano consulta las APIs y regenera los gráficos cada
REFRESH_SECONDS. Las requests de los visitantes sólo leen la caché, por lo
que las páginas responden al instante aunque las APIs estén lentas o caídas.

Ejecución:
  python monitoreo.py
  gunicorn -w 1 --threads 4 -b 0.0.0.0:9999 monitoreo:app   (usar 1 worker)
"""
import io
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
from matplotlib.figure import Figure
import requests
from flask import Flask, Response, abort, render_template_string

# =================================================================
# CONFIGURACIÓN (sobrescribible con variables de entorno)
# =================================================================
# Reemplazadas las IPs, suponiendo que hay internet. 
API_NACIONAL = os.getenv("API_NACIONAL", "http://api2.juanblanc.com.ar")
API_GBA = os.getenv("API_GBA", "http://api3.juanblanc.com.ar")
SADI_URL = os.getenv("SADI_URL", "http://api.juanblanc.com.ar/api/last_sadi")
UPS_URL = os.getenv("UPS_URL", "http://api.juanblanc.com.ar/api/last_ups_data")
DETALLE_NACIONAL_URL = os.getenv(
    "DETALLE_NACIONAL_URL", "https://api2.juanblanc.com.ar/cortes_detalle_agrupados"
)

ENRE_URL = os.getenv("ENRE_URL", f"{API_GBA}/estado_enre_web")
ENRE_TZ = os.getenv("ENRE_TZ", "GMT-3")  # etiqueta de zona horaria de la muestra

REFRESH_SECONDS = int(os.getenv("REFRESH_SECONDS", "120"))
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "5"))
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "9999"))

# Cada "vista" define de dónde salen sus datos
VIEWS = {
    "nacional": {
        "title": "Monitoreo Eléctrico Argentino",
        "chart_title": "Afectados (últimas 4h)",
        "summary_url": f"{API_NACIONAL}/cortes_luz_actual",
        "detail_url": DETALLE_NACIONAL_URL,
        "chart_url": f"{API_NACIONAL}/afectados_ultimas_4h",
    },
    "gba": {
        "title": "Monitoreo Eléctrico GBA / Provincia",
        "chart_title": "Afectados GBA (últimas 4h)",
        "summary_url": None,
        "detail_url": f"{API_GBA}/cortes_luz_oceba?min_afectados=0",
        "chart_url": f"{API_GBA}/afectados_ultimas_4h_amba",
    },
}

COLORS = {"EDESUR": "red", "EDENOR": "blue", "EDEN": "#d62728", "EDES": "#1f77b4",
          "EDEA": "#2ca02c", "EDELAP": "#ff7f0e"}

app = Flask(__name__)
app.jinja_env.globals.update(now=datetime.now)

# =================================================================
# CACHÉ COMPARTIDA
# =================================================================
_lock = threading.Lock()
CACHE = {
    "sadi": {}, "ups": {}, "enre": {},
    "views": {k: {"summary": None, "rows": [], "detail_msg": "Cargando…",
                  "chart": None, "chart_ver": 0} for k in VIEWS},
    "updated": None,
}
_session = requests.Session()


def get_json(url):
    r = _session.get(url, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


# =================================================================
# OBTENCIÓN Y TRANSFORMACIÓN DE DATOS
# =================================================================
def _num(v, default=0):
    try:
        return int(float(v)) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def fmt_int(v):
    return f"{v:,.0f}" if isinstance(v, (int, float)) else None


def fetch_sadi():
    try:
        d = get_json(SADI_URL)
        ts = str(d.get("timestamp", "N/D"))
        return {"power": fmt_int(d.get("DemHoy")),
                "estimated": fmt_int(d.get("Redespacho")),
                "timestamp": ts[11:19] if len(ts) > 19 else ts}
    except Exception:
        return {"power": None, "estimated": None, "timestamp": "Error/N/D"}


def fetch_ups():
    try:
        d = get_json(UPS_URL)
        ts = str(d.get("timestamp", "N/D"))
        return {"load": d.get("loadpct"), "battery": d.get("battery_charge"),
                "timestamp": ts[11:19] if len(ts) > 19 else ts}
    except Exception:
        return {"load": None, "battery": None, "timestamp": "Error/N/D"}


def fetch_enre():
    try:
        d = get_json(ENRE_URL)
        return {"timestamp": d.get("timestamp"),
                "estado": (d.get("estado") or {}).get("estado_operativo")}
    except Exception:
        return {"timestamp": None, "estado": None}


def fetch_summary(url):
    if not url:
        return None
    try:
        r = get_json(url)
        if "message" in r:
            return {"message": r["message"]}
        if "resultados" in r:
            return {"data": r["resultados"]}
        return {"message": "Datos no disponibles"}
    except Exception as e:
        return {"message": f"Error API: {e}"}


_PAREN = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")


def group_detail(items):
    """Suma afectados por (empresa, partido, localidad), ordenado desc."""
    out = {}
    for c in items:
        empresa = c.get("empresa") or "N/D"
        localidad = c.get("localidad") or "Desconocida"
        partido = c.get("partido")
        if not partido:  # formato OCEBA: "Localidad (Partido)"
            m = _PAREN.match(localidad)
            if m:
                localidad, partido = m.group(1), m.group(2)
        partido = partido or "N/D"
        afect = _num(c.get("total_afectados", c.get("afectados", 0)))
        norm = c.get("normalizacion_estimada", c.get("normalizacion")) or "N/D"

        row = out.setdefault((empresa, partido, localidad), {
            "empresa": empresa, "partido": partido, "localidad": localidad,
            "afectados": 0, "normalizacion": "N/D"})
        row["afectados"] += afect
        if norm != "N/D" and (row["normalizacion"] == "N/D" or norm > row["normalizacion"]):
            row["normalizacion"] = norm
    return sorted(out.values(), key=lambda r: r["afectados"], reverse=True)


def fetch_detail(url):
    try:
        r = get_json(url)
        items = r.get("resultados")
        if not isinstance(items, list):
            return [], "Datos no disponibles"
        return group_detail(items), None
    except Exception as e:
        return [], f"Error API detalle: {e}"


def fetch_chart_series(url):
    """Devuelve {empresa: ([datetimes], [valores])} ordenado por tiempo."""
    r = get_json(url)
    acc = {}
    for p in r.get("resultados", []):
        try:
            t = datetime.strptime(p["timestamp"][:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        acc.setdefault(p.get("empresa", "?"), {})
        d = acc[p.get("empresa", "?")]
        d[t] = d.get(t, 0) + _num(p.get("afectados"))
    series = {}
    for emp, d in acc.items():
        ts = sorted(d)
        series[emp] = (ts, [d[t] for t in ts])
    return series


def render_chart(series, title):
    """PNG 640x360 en memoria. Usa Figure directo (sin pyplot: thread-safe)."""
    fig = Figure(figsize=(6.4, 3.6), dpi=100)
    ax = fig.subplots()
    if not series:
        ax.text(0.5, 0.5, "Gráfico no disponible", ha="center", va="center",
                fontsize=12, color="gray")
        ax.set_xticks([])
        ax.set_yticks([])
    else:
        for emp in sorted(series):
            xs, ys = series[emp]
            ax.plot(xs, ys, label=emp, color=COLORS.get(emp, "black"),
                    linewidth=2, marker="o", markersize=3)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.set_xlabel("Hora", fontsize=8)
        ax.set_ylabel("Total afectados", fontsize=8)
        ax.tick_params(axis="x", labelrotation=45, labelsize=7)
        ax.tick_params(axis="y", labelsize=7)
        ax.grid(True, linestyle="--", alpha=0.6)
        ax.legend(fontsize=7, loc="upper left")
    ax.set_title(title, fontsize=10)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()


# =================================================================
# REFRESCO EN SEGUNDO PLANO
# =================================================================
def refresh_view(name):
    cfg = VIEWS[name]
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_sum = ex.submit(fetch_summary, cfg["summary_url"])
        f_det = ex.submit(fetch_detail, cfg["detail_url"])
        f_cht = ex.submit(fetch_chart_series, cfg["chart_url"])
    summary = f_sum.result()
    rows, detail_msg = f_det.result()
    try:
        png = render_chart(f_cht.result(), cfg["chart_title"])
    except Exception as e:
        print(f"[{name}] error gráfico: {e}", flush=True)
        png = None

    with _lock:
        v = CACHE["views"][name]
        v["summary"] = summary
        # si la API falla, conservar la última tabla buena
        if detail_msg is None or not v["rows"]:
            v["rows"], v["detail_msg"] = rows, detail_msg
        if png:
            v["chart"] = png
            v["chart_ver"] += 1
        elif v["chart"] is None:
            v["chart"] = render_chart({}, cfg["chart_title"])
            v["chart_ver"] += 1


def refresh_all():
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_s, f_u, f_e = ex.submit(fetch_sadi), ex.submit(fetch_ups), ex.submit(fetch_enre)
        futs = [ex.submit(refresh_view, n) for n in VIEWS]
    for f in futs:
        try:
            f.result()
        except Exception as e:
            print(f"error refrescando: {e}", flush=True)
    with _lock:
        CACHE["sadi"], CACHE["ups"], CACHE["enre"] = f_s.result(), f_u.result(), f_e.result()
        CACHE["updated"] = datetime.now()


def _loop():
    while True:
        try:
            refresh_all()
        except Exception as e:
            print(f"error en ciclo: {e}", flush=True)
        time.sleep(REFRESH_SECONDS)


_started = False


def start_background():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="refresher").start()


start_background()

# =================================================================
# PLANTILLA (HTML liviano, sin JS, compatible con navegadores viejos)
# =================================================================
TEMPLATE = """<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <title>{{ title }}</title>
    <meta http-equiv="refresh" content="{{ refresh }}">
    <style>
        .grafico-contenedor {
            float: right;
            margin-left: 20px;
            margin-bottom: 20px;
        }
        .clearfix::after {
            content: "";
            clear: both;
            display: table;
        }
    </style>
</head>
<body bgcolor="#FFFFFF" text="#000000">

    <center>
        <h1>{{ title }}</h1>
        {% if view == 'nacional' %}<b>Nacional</b> | <a href="{{ url_for('gba') }}">GBA / Provincia</a>
        {% else %}<a href="{{ url_for('index') }}">Nacional</a> | <b>GBA / Provincia</b>{% endif %}
    </center>

    <hr size="1">

    <div class="grafico-contenedor">
        <h3>{{ chart_title }}</h3>
        <img src="{{ url_for('chart', name=view) }}?v={{ ver }}"
             alt="{{ chart_title }}"
             width="640"
             height="360"
             border="1">
        <center><small>Actualiza cada {{ refresh // 60 }} minutos</small></center>
    </div>

    <div class="clearfix">
        {% if summary %}
        <p><br>
            {% if summary.data %}
                {{ summary.data | replace("Últimos cortes registrados", "<b>Últimos cortes registrados</b>") | replace("Afectados", "<font color='red'>AFECTADOS</font>") | safe }}
            {% elif summary.message %}
                {{ summary.message }}
            {% else %}
                <i>Información de cortes no disponible.</i>
            {% endif %}
        </p>

        <hr size="1">
        {% endif %}

        <h3>Datos del SADI (Demanda Nacional)</h3>
        <table border="1" cellpadding="5" cellspacing="0" width="100%">
            <tr>
                <th bgcolor="#CCCCCC">Detalle</th>
                <th bgcolor="#CCCCCC">Valor</th>
            </tr>
            <tr>
                <td>Demanda Actual (MW)</td>
                <td><b>{{ sadi.power if sadi.power is not none else 'N/D' }}</b></td>
            </tr>
            <tr>
                <td>Demanda Estimada (MW)</td>
                <td>{{ sadi.estimated if sadi.estimated is not none else 'N/D' }}</td>
            </tr>
            <tr>
                <td>Hora de Medición</td>
                <td>{{ sadi.timestamp if sadi.timestamp is not none else 'N/D' }}</td>
            </tr>
        </table>

    </div>

        <hr size="1">

        <h3>Detalle de Afectados por Localidad</h3>
        {% if rows %}
            <table border="1" cellpadding="5" cellspacing="0" width="100%">
                <tr>
                    <th bgcolor="#CCCCCC">Empresa</th>
                    <th bgcolor="#CCCCCC">Partido</th>
                    <th bgcolor="#CCCCCC">Localidad</th>
                    <th bgcolor="#CCCCCC">Total Afectados</th>
                    <th bgcolor="#CCCCCC">Normalización Estimada</th>
                </tr>
                {% for r in rows %}
                <tr>
                    <td>{{ r.empresa }}</td>
                    <td>{{ r.partido }}</td>
                    <td>{{ r.localidad }}</td>
                    <td align="right"><b>{{ "{:,.0f}".format(r.afectados) }}</b></td>
                    <td>{{ r.normalizacion }}</td>
                </tr>
                {% endfor %}
            </table>
        {% else %}
            <p><i>{{ detail_msg or 'No hay detalles de cortes por localidad disponibles.' }}</i></p>
        {% endif %}
    <hr size="1">

    <p>
        <small><i>Generado: {{ now().strftime('%Y-%m-%d %H:%M:%S') }}</i></small><br>
    </p>
<footer class="footnote">
    <p>
    <small><i>Pensado por Juan Blanc. Versión para navegadores retro o conexiones lentas. Adquisición de datos mediante proyecto
        <a href="https://github.com/juanstdio/microservices" target="_blank">Microservices</a>. Testing por <a href="https://github.com/juanchixd" target="_blank">Juan Gonzalez</a>
        y los Mates de la Ceci. Contacto: <a href="mailto:master@juanblanc.com.ar">master@juanblanc.com.ar</a>
        Advertencia: este servicio puede interrumpirse por causas externas como cortes de energía prolongados o caídas del enlace a Internet.
    </small></i>
    </p>
<br><a target="_blank"><img src="https://web.archive.org/web/20230504133252im_/http://hoary.org/browse/msie4.gif" alt="Get IE 6 NOW!" title="Get IE 6 NOW!"></a> <a target="_blank"><img src="https://web.archive.org/web/20070622002154im_/http://mac.sillydog.org/pix/madeonamac.gif" alt="Hosted on" title=""></a></br>

    <table width="100%" cellpadding="0" cellspacing="0">
        <tr>
            <td align="left"><small><i>UPS: Carga {{ ups.load if ups.load is not none else 'N/D' }}% | Batería {{ ups.battery if ups.battery is not none else 'N/D' }}% | Hora de medición {{ ups.timestamp if ups.timestamp is not none else 'N/D' }}</i></small></td>
            <td align="right"><small><i>ENRE: {{ enre.estado if enre.estado else 'N/D' }} | Hora de muestra {{ (enre.timestamp ~ ' (' ~ enre_tz ~ ')') if enre.timestamp else 'N/D' }}</i></small></td>
        </tr>
    </table>
</footer>

</body>
</html>
"""


# =================================================================
# RUTAS
# =================================================================
def render_view(name):
    cfg = VIEWS[name]
    with _lock:
        v = dict(CACHE["views"][name])
        sadi, ups, enre, updated = CACHE["sadi"], CACHE["ups"], CACHE["enre"], CACHE["updated"]
    return render_template_string(
        TEMPLATE, view=name, title=cfg["title"], chart_title=cfg["chart_title"],
        summary=v["summary"], rows=v["rows"], detail_msg=v["detail_msg"],
        ver=v["chart_ver"], sadi=sadi or {}, ups=ups or {}, enre=enre or {}, enre_tz=ENRE_TZ, updated=updated,
        refresh=REFRESH_SECONDS)


@app.route("/")
def index():
    return render_view("nacional")


@app.route("/gba")
def gba():
    return render_view("gba")


@app.route("/chart/<name>.png")
def chart(name):
    if name not in VIEWS:
        abort(404)
    with _lock:
        png = CACHE["views"][name]["chart"]
    if png is None:
        png = render_chart({}, VIEWS[name]["chart_title"])
    return Response(png, mimetype="image/png",
                    headers={"Cache-Control": f"public, max-age={REFRESH_SECONDS}"})


@app.route("/health")
def health():
    with _lock:
        u = CACHE["updated"]
    return {"ok": u is not None, "updated": u.isoformat() if u else None}


if __name__ == "__main__":
    print(f"Servicio en http://{HOST}:{PORT}  (/ y /gba)")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
