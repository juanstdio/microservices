#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import requests
import zipfile
import io
import csv
import mysql.connector
from datetime import datetime, timedelta


# ======================================================
# CONFIG
# ======================================================

NEMO = "PROGRAMACION_DIARIA"

API_DOCS_URL = "https://api.cammesa.com/pub-svc/public/findDocumentosByNemoRango"
API_ATTACHMENT_URL = "https://api.cammesa.com/pub-svc/public/findAttachmentByNemoId"

DB_CONFIG = {
    "host": "xxx.xxx.xxx.xxx",
    "user": "xxx",
    "password": "12345",
    "database": "juanserver",
    "autocommit": False
}

TABLE_NAME = "despacho_reserva_cp"
TABLE_TMP = TABLE_NAME + "_tmp"
TABLE_OLD = "old_" + TABLE_NAME
TABLE_HIST = TABLE_NAME + "_hist"

CSV_NAME_TARGET = "RESERVA_CORTO_PLAZO.csv"
TIMEOUT = 30

COLUMNAS_REQUERIDAS = [
    "AREA", "SERVICIO", "CONDICION", "GRUPO", "HORA", "POSICION",
    "PRECIO", "RESERVA_ASIGNADA", "POT_OFERTADA", "MARGEN",
]


# ======================================================
# UTILIDADES
# ======================================================

def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def rango_hoy():
    hoy = datetime.now()
    desde = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
    hasta = desde + timedelta(days=1) - timedelta(milliseconds=1)
    return (
        desde.strftime("%Y-%m-%dT%H:%M:%S.000-03:00"),
        hasta.strftime("%Y-%m-%dT%H:%M:%S.000-03:00"),
    )


FECHA_DESDE, FECHA_HASTA = rango_hoy()
FECHA_DATO = FECHA_DESDE[:10]  # YYYY-MM-DD


def a_float(val):
    """Convierte a float aceptando coma o punto decimal. Vacío -> None."""
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def a_int(val):
    f = a_float(val)
    return int(f) if f is not None else None


# ======================================================
# 1) DOCUMENTOS
# ======================================================

def buscar_documentos():
    log("[1] Consultando documentos CAMMESA…")
    r = requests.get(
        API_DOCS_URL,
        params={
            "fechadesde": FECHA_DESDE,
            "fechahasta": FECHA_HASTA,
            "nemo": NEMO
        },
        timeout=TIMEOUT
    )
    r.raise_for_status()
    docs = r.json()
    log(f"[1] Documentos encontrados: {len(docs)}")
    if not docs:
        raise RuntimeError("CAMMESA no devolvió documentos para hoy")
    return docs


def seleccionar_documento(documentos):
    log("[2] Seleccionando documento más reciente…")
    doc = sorted(documentos, key=lambda x: x["version"], reverse=True)[0]
    adj = doc["adjuntos"][0]
    log(f"[2] docId: {doc['id']}")
    log(f"[2] ZIP: {adj['nombre']}")
    return doc["id"], adj["nombre"]


# ======================================================
# 2) ZIP
# ======================================================

def descargar_zip(doc_id, zip_name):
    log("[3] Descargando ZIP desde CAMMESA…")
    r = requests.get(
        API_ATTACHMENT_URL,
        params={
            "attachmentId": zip_name,
            "docId": doc_id,
            "nemo": NEMO
        },
        timeout=TIMEOUT
    )
    r.raise_for_status()
    log(f"[3] ZIP descargado ({len(r.content)} bytes)")
    return io.BytesIO(r.content)


# ======================================================
# 3) PARSE RESERVA_CORTO_PLAZO
# ======================================================

def leer_reserva(zip_bytes):
    log("[4] Abriendo ZIP…")
    registros = []

    with zipfile.ZipFile(zip_bytes) as z:
        archivos = z.namelist()
        log(f"[4] Archivos dentro del ZIP: {archivos}")

        # Búsqueda sin distinguir mayúsculas (y tolerando subcarpetas)
        nombre_real = None
        for n in archivos:
            if n.split("/")[-1].upper() == CSV_NAME_TARGET.upper():
                nombre_real = n
                break

        if nombre_real is None:
            raise RuntimeError(f"{CSV_NAME_TARGET} no existe en el ZIP")

        log(f"[4] Leyendo {nombre_real}…")

        with z.open(nombre_real) as f:
            raw = f.read()

    try:
        text = raw.decode("utf-8-sig")
        log("[4] Encoding detectado: utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin1")
        log("[4] Encoding detectado: latin1")

    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        raise RuntimeError("El CSV está vacío")

    header_line = lines[0]

    # Detectar delimitador real
    delimiter = max([",", ";", "\t"], key=header_line.count)
    log(f"[4] Delimitador detectado: {delimiter!r}")

    reader = csv.reader(lines, delimiter=delimiter)
    headers = [h.strip().upper() for h in next(reader)]
    log(f"[4] Headers detectados: {headers}")

    idx = {name: i for i, name in enumerate(headers)}

    faltan = [c for c in COLUMNAS_REQUERIDAS if c not in idx]
    if faltan:
        raise RuntimeError(f"Faltan columnas en el CSV: {faltan}")

    for row in reader:
        if not row or len(row) < len(headers):
            continue

        hora = a_int(row[idx["HORA"]])
        if hora is None:
            continue

        registros.append((
            FECHA_DATO,
            row[idx["AREA"]].strip(),
            row[idx["SERVICIO"]].strip(),
            row[idx["CONDICION"]].strip(),
            row[idx["GRUPO"]].strip(),
            hora,
            a_int(row[idx["POSICION"]]),
            a_float(row[idx["PRECIO"]]),
            a_float(row[idx["RESERVA_ASIGNADA"]]),
            a_float(row[idx["POT_OFERTADA"]]),
            a_float(row[idx["MARGEN"]]),
        ))

    log(f"[4] Registros parseados: {len(registros)}")
    return registros


# ======================================================
# 4) INSERT DB
# ======================================================

CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    id               BIGINT AUTO_INCREMENT PRIMARY KEY,
    fecha            DATE          NOT NULL,
    area             VARCHAR(50)   NULL,
    servicio         VARCHAR(100)  NOT NULL,
    condicion        VARCHAR(30)   NULL,
    grupo            VARCHAR(50)   NOT NULL,
    hora             TINYINT       NOT NULL,
    posicion         INT           NULL,
    precio           DECIMAL(12,4) NULL,
    reserva_asignada DECIMAL(12,3) NULL,
    pot_ofertada     DECIMAL(12,3) NULL,
    margen           DECIMAL(12,3) NULL,
    KEY idx_fecha_hora (fecha, hora),
    KEY idx_grupo (grupo),
    KEY idx_servicio (servicio)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


CREATE_HIST_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_HIST} (
    id               BIGINT AUTO_INCREMENT PRIMARY KEY,
    fecha            DATE          NOT NULL,
    area             VARCHAR(50)   NULL,
    servicio         VARCHAR(100)  NOT NULL,
    condicion        VARCHAR(30)   NULL,
    grupo            VARCHAR(50)   NOT NULL,
    hora             TINYINT       NOT NULL,
    posicion         INT           NULL,
    precio           DECIMAL(12,4) NULL,
    reserva_asignada DECIMAL(12,3) NULL,
    pot_ofertada     DECIMAL(12,3) NULL,
    margen           DECIMAL(12,3) NULL,
    cargado_en       TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_fecha (fecha),
    KEY idx_fecha_grupo_hora (fecha, grupo, hora),
    KEY idx_servicio (servicio)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def cargar_en_db(registros):
    if not registros:
        raise RuntimeError("No hay registros para cargar; no se toca la tabla")

    log("Conectando a la base de datos")
    cnx = mysql.connector.connect(**DB_CONFIG)
    cur = cnx.cursor()

    try:
        # Crea la tabla definitiva si todavía no existe
        cur.execute(CREATE_TABLE_SQL)
        cur.execute(CREATE_HIST_SQL)

        log(f"Creando tabla temporal {TABLE_TMP}")
        cur.execute(f"DROP TABLE IF EXISTS {TABLE_TMP}")
        cur.execute(f"CREATE TABLE {TABLE_TMP} LIKE {TABLE_NAME}")

        insert_sql = f"""
            INSERT INTO {TABLE_TMP}
                (fecha, area, servicio, condicion, grupo, hora, posicion,
                 precio, reserva_asignada, pot_ofertada, margen)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """

        log("Insertando datos en tabla temporal")
        cur.executemany(insert_sql, registros)
        log(f"{cur.rowcount} filas insertadas")

        # Histórico: se borra la fecha y se vuelve a cargar (re-ejecutar el
        # script el mismo día no duplica datos). Todo en la misma transacción.
        log(f"Actualizando histórico {TABLE_HIST} para {FECHA_DATO}")
        cur.execute(f"DELETE FROM {TABLE_HIST} WHERE fecha = %s", (FECHA_DATO,))
        cur.execute(f"""
            INSERT INTO {TABLE_HIST}
                (fecha, area, servicio, condicion, grupo, hora, posicion,
                 precio, reserva_asignada, pot_ofertada, margen)
            SELECT fecha, area, servicio, condicion, grupo, hora, posicion,
                   precio, reserva_asignada, pot_ofertada, margen
            FROM {TABLE_TMP}
        """)
        log(f"{cur.rowcount} filas en histórico")
        cnx.commit()

        log("Iniciando swap atómico de tablas")
        cur.execute(f"DROP TABLE IF EXISTS {TABLE_OLD}")
        cur.execute(f"""
            RENAME TABLE
                {TABLE_NAME} TO {TABLE_OLD},
                {TABLE_TMP} TO {TABLE_NAME}
        """)
        cur.execute(f"DROP TABLE {TABLE_OLD}")
        cnx.commit()

        log("Swap completado correctamente")

    except Exception:
        cnx.rollback()
        raise
    finally:
        cur.close()
        cnx.close()
        log("Conexión DB cerrada")


# ======================================================
# MAIN
# ======================================================

def main():
    print("======================================")
    print(" CAMMESA RESERVA CORTO PLAZO - INICIO")
    print(" Fecha:", datetime.now())
    print("======================================")
    log(f"Cargando {NEMO} para fecha: {FECHA_DATO}")

    documentos = buscar_documentos()
    doc_id, zip_name = seleccionar_documento(documentos)
    zip_bytes = descargar_zip(doc_id, zip_name)
    registros = leer_reserva(zip_bytes)
    cargar_en_db(registros)

    print("======================================")
    print(" CAMMESA RESERVA CORTO PLAZO - FIN")
    print(" Fecha:", datetime.now())
    print("======================================")


if __name__ == "__main__":
    main()
