#!/usr/bin/env python3
"""
CAMMESA: Carga multirregión con RENAME TABLE atómico para cammesa_regiones_hoy
y respaldo histórico inmutable de auditoría en cammesa_regiones_hist.
"""

import argparse
import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import mysql.connector
import requests
from dotenv import load_dotenv

load_dotenv()

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
BASE_URL = "https://api.cammesa.com/demanda-svc/demanda/ObtieneDemandaYTemperaturaRegion"
USER_AGENT = "Mozilla/5.0 (compatible; CAMMESA-AtomicLoader/1.0)"

DDL = [
    """
    CREATE TABLE IF NOT EXISTS cammesa_regiones_hist (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        id_region INT NOT NULL,
        fecha_hora DATETIME NOT NULL,
        dem_hoy INT NULL,
        dem_ayer INT NULL,
        dem_sem_ant INT NULL,
        predespacho INT NULL,
        redespacho INT NULL,
        temperatura DECIMAL(5,2) NULL,
        registrado_en DATETIME NOT NULL COMMENT 'Momento exacto en que se capturó esta versión',
        PRIMARY KEY (id),
        KEY idx_fecha_hora (fecha_hora),
        KEY idx_region (id_region),
        KEY idx_registrado (registrado_en)
    ) ENGINE=InnoDB
    """,
    """
    CREATE TABLE IF NOT EXISTS cammesa_regiones_hoy (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        id_region INT NOT NULL,
        fecha_hora DATETIME NOT NULL,
        dem_hoy INT NULL,
        dem_ayer INT NULL,
        dem_sem_ant INT NULL,
        predespacho INT NULL,
        redespacho INT NULL,
        temperatura DECIMAL(5,2) NULL,
        actualizado_en DATETIME NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_region_fecha_hoy (id_region, fecha_hora),
        KEY idx_fecha_hora (fecha_hora)
    ) ENGINE=InnoDB
    """,
]


def now_local_naive():
    return datetime.now(TZ).replace(tzinfo=None, microsecond=0)


def connect():
    password = os.getenv("DB_PASSWORD")
    if password is None:
        raise RuntimeError("Falta DB_PASSWORD en el entorno o archivo .env")
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "xxx.xxx.xxx.xxx"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "dfbnkazdf lkjsdf"),
        password="asdfasdasd",
        database=os.getenv("DB_NAME", "juanserver"),
        autocommit=False,
    )


def session_create():
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Referer": "https://cammesaweb.cammesa.com/",
        "Origin": "https://cammesaweb.cammesa.com",
    })
    return s


def convert_datetime(dt_str):
    dt = datetime.fromisoformat(dt_str[:-12])
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def archivar_dias_anteriores(cur, today_str):
    """Mueve los datos de días pasados desde la tabla de hoy hacia el histórico de auditoría."""
    logging.info("Verificando si hay registros de días anteriores para archivar...")
    
    # 1. Copiar al histórico de auditoría
    cur.execute("""
        INSERT INTO cammesa_regiones_hist 
        (id_region, fecha_hora, dem_hoy, dem_ayer, dem_sem_ant, predespacho, redespacho, temperatura, registrado_en)
        SELECT id_region, fecha_hora, dem_hoy, dem_ayer, dem_sem_ant, predespacho, redespacho, temperatura, actualizado_en
        FROM cammesa_regiones_hoy
        WHERE DATE(fecha_hora) < %s
    """, (today_str,))
    
    archivados = cur.rowcount
    if archivados > 0:
        logging.info("Se archivaron %d registros en 'cammesa_regiones_hist'.", archivados)

    # 2. Borrar esos días viejos de la tabla operativa de hoy
    cur.execute("""
        DELETE FROM cammesa_regiones_hoy 
        WHERE DATE(fecha_hora) < %s
    """, (today_str,))


def procesar_y_volcar_con_rename(cur, session, regiones, today_str, observed_at):
    """
    Crea una tabla temporal (cammesa_regiones_tmp) basada en cammesa_regiones_hoy,
    inserta y procesa los datos actuales, y realiza un RENAME TABLE atómico.
    """
    db_name = os.getenv("DB_NAME", "juanserver")
    
    # 1. Dropear tabla temporal vieja si quedó colgada por un fallo previo
    cur.execute(f"DROP TABLE IF EXISTS {db_name}.cammesa_regiones_tmp;")

    # 2. Crear tabla temporal clonando la estructura y datos actuales de hoy (para no perder el día)
    logging.info("🧱 Creando tabla temporal a partir de cammesa_regiones_hoy...")
    cur.execute(f"CREATE TABLE {db_name}.cammesa_regiones_tmp LIKE {db_name}.cammesa_regiones_hoy;")
    
    # Copiamos los registros que ya tiene 'hoy' para llenarla con la base existente
    cur.execute(f"""
        INSERT INTO {db_name}.cammesa_regiones_tmp 
        (id_region, fecha_hora, dem_hoy, dem_ayer, dem_sem_ant, predespacho, redespacho, temperatura, actualizado_en)
        SELECT id_region, fecha_hora, dem_hoy, dem_ayer, dem_sem_ant, predespacho, redespacho, temperatura, actualizado_en
        FROM {db_name}.cammesa_regiones_hoy
    """)

    # 3. Procesar las regiones y hacer los inserts sobre la tabla temporal
    for region_id in regiones:
        url = f"{BASE_URL}?id_region={region_id}"
        logging.info("Consultando API para región %s...", region_id)
        r = session.get(url, timeout=30)
        r.raise_for_status()
        data_list = r.json()

        ultimo_valor = {
            "demAyer": None,
            "demSemAnt": None,
            "Predespacho": None,
            "Temperatura": None,
        }

        registros_procesados = 0
        for data in data_list:
            fecha_str = convert_datetime(data.get("fecha", "1970-01-01T00:00:00.000-0300"))
            
            # Solo procesamos el día actual
            if not fecha_str.startswith(today_str):
                continue

            dem_hoy = data.get("demHoy")
            dem_ayer = data.get("demAyer")
            dem_sem_ant = data.get("demSemanaAnt")
            predespacho = data.get("demPrevista")
            temperatura = data.get("temperatura") or data.get("temp")

            current_row = {
                "fecha": fecha_str,
                "dem_hoy": dem_hoy,
                "dem_ayer": dem_ayer,
                "dem_sem_ant": dem_sem_ant,
                "predespacho": predespacho,
                "temperatura": temperatura
            }

            for key in ["demAyer", "demSemAnt", "Predespacho", "Temperatura"]:
                mapped_key = "dem_ayer" if key == "demAyer" else ("dem_sem_ant" if key == "demSemAnt" else ("predespacho" if key == "Predespacho" else "temperatura"))
                if current_row[mapped_key] is not None:
                    ultimo_valor[key] = current_row[mapped_key]
                else:
                    current_row[mapped_key] = ultimo_valor[key]

            redespacho = current_row["predespacho"]

            # Insertamos o actualizamos en la tabla temporal (cammesa_regiones_tmp)
            cur.execute(f"""
                INSERT INTO {db_name}.cammesa_regiones_tmp 
                (id_region, fecha_hora, dem_hoy, dem_ayer, dem_sem_ant, predespacho, redespacho, temperatura, actualizado_en)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    dem_hoy = VALUES(dem_hoy),
                    dem_ayer = VALUES(dem_ayer),
                    dem_sem_ant = VALUES(dem_sem_ant),
                    predespacho = VALUES(predespacho),
                    redespacho = VALUES(redespacho),
                    temperatura = VALUES(temperatura),
                    actualizado_en = VALUES(actualizado_en)
            """, (
                region_id,
                current_row["fecha"],
                current_row["dem_hoy"],
                current_row["dem_ayer"],
                current_row["dem_sem_ant"],
                current_row["predespacho"],
                redespacho,
                current_row["temperatura"],
                observed_at
            ))
            registros_procesados += 1

        logging.info("Región %s: %d registros preparados en tabla temporal.", region_id, registros_procesados)

    # 4. RENAME TABLE atómico para reemplazar la tabla de producción instantáneamente sin bloqueos
    logging.info("🔁 Ejecutando RENAME TABLE atómico...")
    cur.execute(f"""
        RENAME TABLE {db_name}.cammesa_regiones_hoy TO {db_name}.cammesa_regiones_old,
                     {db_name}.cammesa_regiones_tmp TO {db_name}.cammesa_regiones_hoy;
    """)

    # 5. Eliminar la tabla vieja
    logging.info("🧹 Eliminando tabla temporal vieja...")
    cur.execute(f"DROP TABLE {db_name}.cammesa_regiones_old;")


def main():
    parser = argparse.ArgumentParser(description="Carga CAMMESA con RENAME atómico y auditoría")
    parser.add_argument("--init", action="store_true", help="Crear las tablas en la base de datos")
    parser.add_argument("--regiones", nargs="+", type=int, default=[1078, 1077], help="IDs de región (default: 1078 1077)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    
    conn = connect()
    try:
        cur = conn.cursor()
        if args.init:
            for stmt in DDL:
                cur.execute(stmt)
            conn.commit()
            logging.info("Tablas inicializadas correctamente.")
            return

        observed_at = now_local_naive()
        today_str = datetime.now(TZ).strftime('%Y-%m-%d')

        # 1. Archivar días anteriores al histórico de auditoría
        archivar_dias_anteriores(cur, today_str)

        # 2. Procesar datos frescos usando la estrategia de RENAME atómico
        session = session_create()
        procesar_y_volcar_con_rename(cur, session, args.regiones, today_str, observed_at)

        conn.commit()
        logging.info("✅ Actualización atómica completada con éxito.")

    except Exception as exc:
        conn.rollback()
        logging.exception("❌ Error durante la ejecución, se aplicó rollback: %s", exc)
        raise
    finally:
        if 'cur' in locals():
            cur.close()
        conn.close()


if __name__ == "__main__":
    main()
