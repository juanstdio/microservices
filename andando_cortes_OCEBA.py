mport os
import re
import sys
import requests
import mysql.connector
from bs4 import BeautifulSoup
from datetime import datetime

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
URL_TEMPLATE = "https://oceba.gba.gov.ar/nueva_web/s.php?i=123&distribuidora={id}"

DISTRIBUIDORAS = {
    1: "EDELAP",
    2: "EDEA",
    3: "EDEN",
    4: "EDES",
}

DB_CONFIG = {
    "host": "xxx.xxx.xxx.xxx",
    "database": "juanserver",
    "user": "oceba_loader",
    "password": "12345",
}

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; oceba-loader/1.0)"}

# Textos de cada sección en la página (sin acentos para evitar problemas de encoding)
SECCIONES = {"Media Tensi": "MT", "Baja Tensi": "BT"}


# ---------------------------------------------------------------------------
# Helpers de parseo
# ---------------------------------------------------------------------------
def limpiar(txt):
    txt = re.sub(r"\s+", " ", txt or "").strip()
    return txt or None


def parse_datetime(txt):
    txt = limpiar(txt)
    if not txt:
        return None
    try:
        return datetime.strptime(txt, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_int(txt):
    digitos = re.sub(r"\D", "", txt or "")  # soporta "419.644"
    return int(digitos) if digitos else None


def parse_pagina(html, dist_id, nombre, fecha_carga):
    """Devuelve lista de tuplas listas para insertar (solo MT y BT)."""
    soup = BeautifulSoup(html, "html.parser")

    # "Ultima actualizacion: 22:25"
    ult_act = None
    m = re.search(r"actualizaci[oó]n:\s*(\d{1,2}:\d{2})", soup.get_text(" "), re.I)
    if m:
        ult_act = m.group(1) + ":00"

    filas = []
    secciones_encontradas = 0

    for p in soup.find_all("p"):
        titulo = limpiar(p.get_text())
        if not titulo or "Interrupciones en el Servicio de" not in titulo:
            continue

        tipo = next((t for clave, t in SECCIONES.items() if clave in titulo), None)
        if tipo is None:
            continue

        # La tabla está en el div hermano del div que contiene el <p>
        contenedor = p.find_parent("div").find_next_sibling("div")
        tabla = contenedor.find("table") if contenedor else None
        if tabla is None:
            continue

        secciones_encontradas += 1

        for tr in tabla.select("tbody tr"):
            tds = [limpiar(td.get_text(" ")) for td in tr.find_all("td")]
            if len(tds) != 5:  # fila "Sin datos..." (colspan) u otra cosa
                continue
            partido, area, subest, hora, usuarios = tds
            filas.append((
                dist_id, nombre, tipo,
                partido, area, subest,
                parse_datetime(hora),
                parse_int(usuarios),
                ult_act,
                fecha_carga,
            ))

    # Si no aparece ninguna sección, la página cambió o vino mal: NO tocar la DB
    if secciones_encontradas == 0:
        raise ValueError("No se encontraron las secciones de MT/BT (¿cambió el HTML?)")

    return filas


# ---------------------------------------------------------------------------
# 1) Scraping (se hace TODO antes de tocar la base)
# ---------------------------------------------------------------------------
fecha_carga = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
datos = []          # filas a insertar
fallidas = []       # distribuidoras que fallaron

for dist_id, nombre in DISTRIBUIDORAS.items():
    url = URL_TEMPLATE.format(id=dist_id)
    try:
        print(f"🌐 Consultando {nombre} ({url})")
        response = requests.get(url, headers=HEADERS, timeout=30)
        response.raise_for_status()
        response.encoding = "utf-8"
        filas = parse_pagina(response.text, dist_id, nombre, fecha_carga)
        print(f"   → {len(filas)} interrupciones MT/BT")
        datos.extend(filas)
    except (requests.RequestException, ValueError) as err:
        print(f"❌ Error con {nombre}: {err}")
        fallidas.append(dist_id)

if len(fallidas) == len(DISTRIBUIDORAS):
    print("❌ Fallaron todas las distribuidoras, no se modifica la base")
    sys.exit(1)

# ---------------------------------------------------------------------------
# 2) Carga en MySQL con rename atómico
# ---------------------------------------------------------------------------
INSERT_SQL = """
    INSERT INTO juanserver.oceba_ro
        (distribuidora_id, distribuidora, tipo, partido, area,
         subestacion_alimentador, hora_normalizacion, usuarios_afectados,
         ultima_actualizacion, fecha_carga)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

try:
    connection = mysql.connector.connect(**DB_CONFIG)
    print("✅ Conexión a MySQL establecida")

    if connection.is_connected():
        cursor = connection.cursor()

        # Tabla de histórico (se crea sola si no existe)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS juanserver.oceba_historico (
                id                       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                distribuidora_id         TINYINT UNSIGNED NOT NULL,
                distribuidora            VARCHAR(10) NOT NULL,
                tipo                     ENUM('MT','BT') NOT NULL,
                partido                  VARCHAR(100) NOT NULL,
                area                     VARCHAR(100) NULL,
                subestacion_alimentador  VARCHAR(200) NULL,
                hora_normalizacion       DATETIME NULL,
                usuarios_afectados       INT UNSIGNED NULL,
                ultima_actualizacion     TIME NULL,
                fecha_carga              DATETIME NOT NULL,
                fecha_snapshot           DATETIME NOT NULL,
                PRIMARY KEY (id),
                KEY idx_snapshot (fecha_snapshot),
                KEY idx_dist_snapshot (distribuidora_id, fecha_snapshot)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        # Limpiar tabla temporal anterior
        print("🔁 Dropeando tabla temporal vieja")
        cursor.execute("DROP TABLE IF EXISTS juanserver.oceba_ro;")
        cursor.execute("DROP TABLE IF EXISTS juanserver.oceba_temp;")

        # Crear nueva tabla como copia de la original
        print("🧱 Creando tabla temporal a partir de la original")
        cursor.execute("CREATE TABLE juanserver.oceba_ro LIKE juanserver.oceba_interrupciones;")

        # Insertar datos nuevos
        print(f"⬇️ Insertando {len(datos)} filas")
        if datos:
            cursor.executemany(INSERT_SQL, datos)

        # Para distribuidoras que fallaron, conservar los datos anteriores
        for dist_id in fallidas:
            print(f"⚠️ Conservando datos previos de {DISTRIBUIDORAS[dist_id]}")
            cursor.execute("""
                INSERT INTO juanserver.oceba_ro
                    (distribuidora_id, distribuidora, tipo, partido, area,
                     subestacion_alimentador, hora_normalizacion, usuarios_afectados,
                     ultima_actualizacion, fecha_carga)
                SELECT distribuidora_id, distribuidora, tipo, partido, area,
                       subestacion_alimentador, hora_normalizacion, usuarios_afectados,
                       ultima_actualizacion, fecha_carga
                FROM juanserver.oceba_interrupciones
                WHERE distribuidora_id = %s
            """, (dist_id,))

        connection.commit()
        print("✅ Datos insertados exitosamente en la tabla temporal")

        # Intercambio atómico: los lectores nunca ven la tabla vacía o a medio cargar
        print("🔁 Renombrando tablas (atómico)")
        cursor.execute("""
            RENAME TABLE juanserver.oceba_interrupciones TO juanserver.oceba_temp,
                         juanserver.oceba_ro TO juanserver.oceba_interrupciones;
        """)

        # Snapshot: lo que había en la tabla anterior (ahora oceba_temp) se archiva en el histórico.
        # Se hace DESPUÉS del rename para no demorar el intercambio; si falla, no afecta a la tabla viva.
        print("📸 Guardando snapshot de la tabla anterior en oceba_historico")
        try:
            cursor.execute("""
                INSERT INTO juanserver.oceba_historico
                    (distribuidora_id, distribuidora, tipo, partido, area,
                     subestacion_alimentador, hora_normalizacion, usuarios_afectados,
                     ultima_actualizacion, fecha_carga, fecha_snapshot)
                SELECT distribuidora_id, distribuidora, tipo, partido, area,
                       subestacion_alimentador, hora_normalizacion, usuarios_afectados,
                       ultima_actualizacion, fecha_carga, %s
                FROM juanserver.oceba_temp
            """, (fecha_carga,))
            connection.commit()
            print(f"✅ {cursor.rowcount} filas archivadas en oceba_historico")
        except mysql.connector.Error as hist_err:
            print(f"⚠️ No se pudo guardar el snapshot histórico: {hist_err}")

        # Eliminar la tabla vieja
        print("🧹 Eliminando tabla vieja")
        cursor.execute("DROP TABLE juanserver.oceba_temp;")

except mysql.connector.Error as db_err:
    print(f"❌ Error de conexión o ejecución en MySQL: {db_err}")
    sys.exit(1)

finally:
    if 'connection' in locals() and connection.is_connected():
        cursor.close()
        connection.close()
        print("🔌 Conexión a MySQL cerrada correctamente")

sys.exit(1 if fallidas else 0)
