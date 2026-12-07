#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import uuid
import logging
import requests
import mysql.connector

from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo


# ============================================================
# CONFIGURACI ^sN
# ============================================================

DB_HOST = "xxx.xxx.xxx.xxx"
DB_PORT = 3306
DB_USER = "testuser"
DB_PASSWORD = "OS_Environ"

CATALOG_SCHEMA = "juanserver_dev"
CATALOG_TABLE = "regiones_demanda"

SCHEMA = "juanserver"

TABLE = "cammesa_demanda_regional"
TABLE_RO = "cammesa_demanda_regional_ro"
TABLE_TMP = "cammesa_demanda_regional_tmp"
TABLE_HISTORY = "cammesa_demanda_regional_historico"

API_URL = (
    "https://api.cammesa.com/demanda-svc/demanda/"
    "ObtieneDemandaYTemperaturaRegion"
)

REQUEST_TIMEOUT = 25
REQUEST_RETRIES = 3
RETRY_DELAY = 2

LOG_FILE = "/home/juan/00cammesa/demada_pais_loco/ingesta.log"

LOCAL_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


# ============================================================
# COLUMNAS DE DATOS
# ============================================================

DATA_COLUMNS = [
    "id_region",
    "id_elemento",
    "nombre_region",
    "id_padre",
    "fecha",
    "fecha_carga",
    "demHoy",
    "demAyer",
    "demSemanaAnt",
    "demPrevista",
    "tempHoy",
    "tempAyer",
    "tempSemanaAnt",
]


# ============================================================
# LOGGING
# ============================================================

os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)

log = logging.getLogger("cammesa_ingesta")


# ============================================================
# UTILIDADES
# ============================================================

def now_local():
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def qualified(schema, table):
    return f"`{schema}`.`{table}`"


def decimal_or_none(value):
    if value is None or value == "":
        return None

    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"Valor numérico inválido: {value!r}")


def parse_fecha(value):
    if not value:
        raise ValueError("La respuesta no contiene fecha")

    try:
        # Ejemplo CAMMESA:
        # 2026-11-25T00:00:00.000-0300
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        # MySQL DATETIME guarda hora local sin timezone.
        return parsed.replace(tzinfo=None)

    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"No se pudo interpretar la fecha {value!r}"
        ) from exc


# ============================================================
# CONEXIÓN MYSQL
# ============================================================

def connect_db():

    if not DB_PASSWORD:
        raise RuntimeError(
            "Falta la variable de entorno INGESTA_DB_PASSWORD"
        )

    log.info("Conectando a MariaDB...")

    connection = mysql.connector.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=SCHEMA,
        connection_timeout=15,
        autocommit=False,
    )

    log.info("Conexión a MariaDB establecida")

    return connection


# ============================================================
# VALIDACIÓN DE TABLAS
# ============================================================

def table_exists(cursor, schema, table):

    cursor.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        """,
        (schema, table),
    )

    return cursor.fetchone()["COUNT(*)"] > 0


def validate_table_structure(cursor, schema, table, required):

    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        """,
        (schema, table),
    )

    existing = {
        row["COLUMN_NAME"]
        for row in cursor.fetchall()
    }

    missing = set(required) - existing

    if missing:
        raise RuntimeError(
            f"Tabla {schema}.{table} incompatible. "
            f"Faltan columnas: {', '.join(sorted(missing))}"
        )

    cursor.execute(
        """
        SELECT ENGINE
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        """,
        (schema, table),
    )

    result = cursor.fetchone()

    if not result or (result["ENGINE"] or "").upper() != "INNODB":
        raise RuntimeError(
            f"La tabla {schema}.{table} debe utilizar InnoDB"
        )

    log.info(
        "Estructura validada: %s.%s",
        schema,
        table,
    )



def validate_tables(cursor):

    validate_table_structure(
        cursor,
        SCHEMA,
        TABLE,
        [
            "id",
            "source_id",
            "id_elemento",
            "nombre_region",
            "fecha",
            "fecha_carga",
            "demHoy",
            "demAyer",
            "demSemanaAnt",
            "demPrevista",
            "tempHoy",
            "tempAyer",
            "tempSemanaAnt",
        ],
    )

    validate_table_structure(
        cursor,
        SCHEMA,
        TABLE_HISTORY,
        [
            "snapshot_id",
            "run_id",
            "snapshot_at",
            "source_row_id",
            "id_region",
            "id_elemento",
            "nombre_region",
            "id_padre",
            "fecha",
            "fecha_carga",
            "demHoy",
            "demAyer",
            "demSemanaAnt",
            "demPrevista",
            "tempHoy",
            "tempAyer",
            "tempSemanaAnt",
        ],
    )

# ============================================================
# CATÁLOGO DE REGIONES
# ============================================================

def get_regions(cursor):

    log.info("Leyendo catálogo de regiones CAMMESA...")

    cursor.execute(
        f"""
        SELECT
            id,
            idElemento,
            nombre,
            idPadre
        FROM {qualified(CATALOG_SCHEMA, CATALOG_TABLE)}
        WHERE id IS NOT NULL
        ORDER BY id
        """
    )

    source_rows = cursor.fetchall()

    regions = []

    for row in source_rows:

        try:
            region = {
                "id_region": int(row["id"]),
                "id_elemento": int(row["idElemento"]),
                "nombre_region": str(row["nombre"]),
                "id_padre": (
                    int(row["idPadre"])
                    if row["idPadre"] is not None
                    else None
                ),
            }

            regions.append(region)

        except (TypeError, ValueError, KeyError) as exc:
            log.warning(
                "Registro de catálogo ignorado por datos inválidos: %s. Error: %s",
                row,
                exc,
            )

    if not regions:
        raise RuntimeError(
            "El catálogo no contiene regiones consultables"
        )

    # Evitar consultas duplicadas si el catálogo tiene IDs repetidos.
    unique = {}

    for region in regions:
        unique[region["id_region"]] = region

    regions = list(unique.values())

    log.info(
        "Regiones consultables encontradas: %s",
        len(regions),
    )

    return regions


# ============================================================
# CONSULTA CAMMESA
# ============================================================

def parse_region(region, payload, fecha_carga):

    if not isinstance(payload, list):
        raise ValueError(
            "La respuesta JSON no es una lista"
        )

    parsed_rows = []

    for item in payload:

        if not isinstance(item, dict):
            raise ValueError(
                "La respuesta contiene un registro inválido"
            )

        row = {
            "id_region": region["id_region"],
            "id_elemento": region["id_elemento"],
            "nombre_region": region["nombre_region"],
            "id_padre": region["id_padre"],
            "fecha": parse_fecha(item.get("fecha")),
            "fecha_carga": fecha_carga,

            "demHoy": decimal_or_none(item.get("demHoy")),
            "demAyer": decimal_or_none(item.get("demAyer")),
            "demSemanaAnt": decimal_or_none(
                item.get("demSemanaAnt")
            ),
            "demPrevista": decimal_or_none(
                item.get("demPrevista")
            ),

            "tempHoy": decimal_or_none(item.get("tempHoy")),
            "tempAyer": decimal_or_none(item.get("tempAyer")),
            "tempSemanaAnt": decimal_or_none(
                item.get("tempSemanaAnt")
            ),
        }

        parsed_rows.append(row)

    return parsed_rows


def fetch_region(session, region, fecha_carga):

    region_id = region["id_region"]
    nombre = region["nombre_region"]

    url_params = {
        # IMPORTANTE: solamente se utiliza id.
        "id_region": region_id,
    }

    for attempt in range(1, REQUEST_RETRIES + 1):

        try:

            response = session.get(
                API_URL,
                params=url_params,
                timeout=REQUEST_TIMEOUT,
            )

            response.raise_for_status()

            try:
                payload = response.json()
            except ValueError as exc:
                raise ValueError(
                    "CAMMESA devolvió JSON inválido"
                ) from exc

            if not isinstance(payload, list):
                raise ValueError(
                    "CAMMESA devolvió un formato inesperado"
                )

            if not payload:

                log.warning(
                    "%s (%s): CAMMESA devolvió lista vacía",
                    nombre,
                    region_id,
                )

                return {
                    "ok": False,
                    "rows": [],
                    "reason": "Respuesta vacía",
                }

            rows = parse_region(
                region,
                payload,
                fecha_carga,
            )

            log.info(
                "%s (%s): %s registros",
                nombre,
                region_id,
                len(rows),
            )

            return {
                "ok": True,
                "rows": rows,
                "reason": None,
            }

        except requests.RequestException as exc:

            log.warning(
                "%s (%s): error HTTP/intento %s de %s: %s",
                nombre,
                region_id,
                attempt,
                REQUEST_RETRIES,
                exc,
            )

        except (ValueError, TypeError, KeyError) as exc:

            log.error(
                "%s (%s): error procesando respuesta: %s",
                nombre,
                region_id,
                exc,
            )

            return {
                "ok": False,
                "rows": [],
                "reason": str(exc),
            }

        except Exception as exc:

            log.exception(
                "%s (%s): error inesperado: %s",
                nombre,
                region_id,
                exc,
            )

        if attempt < REQUEST_RETRIES:
            time.sleep(RETRY_DELAY)

    return {
        "ok": False,
        "rows": [],
        "reason": "Se agotaron los intentos de consulta",
    }


def collect_regions(regions, fecha_carga):

    log.info("Iniciando consultas a CAMMESA...")

    results = {}

    ok_count = 0
    empty_or_error_count = 0

    with requests.Session() as session:

        session.headers.update({
            "User-Agent": "MonitoreoElectricoArgentino/1.0",
            "Accept": "application/json",
        })

        for region in regions:

            region_id = region["id_region"]

            log.info(
                "Consultando %s (id_region=%s)",
                region["nombre_region"],
                region_id,
            )

            result = fetch_region(
                session,
                region,
                fecha_carga,
            )

            results[region_id] = result

            if result["ok"]:
                ok_count += 1
            else:
                empty_or_error_count += 1

    log.info(
        "Resumen consultas: OK=%s | vacías/errores=%s",
        ok_count,
        empty_or_error_count,
    )

    return results


# ============================================================
# CONSERVAR DATOS ANTERIORES
# ============================================================

def build_dataset(cursor, regions, results):

    dataset = []

    # Columnas reales de la tabla principal.
    source_columns = [
        "source_id",
        "id_elemento",
        "nombre_region",
        "fecha",
        "fecha_carga",
        "demHoy",
        "demAyer",
        "demSemanaAnt",
        "demPrevista",
        "tempHoy",
        "tempAyer",
        "tempSemanaAnt",
    ]

    select_columns = ", ".join(
        f"`{column}`" for column in source_columns
    )

    for region in regions:

        region_id = region["id_region"]
        name = region["nombre_region"]
        result = results[region_id]

        if result["ok"]:

            for row in result["rows"]:

                dataset.append((
                    row["id_region"],       # source_id
                    row["id_elemento"],
                    row["nombre_region"],
                    row["fecha"],
                    row["fecha_carga"],
                    row["demHoy"],
                    row["demAyer"],
                    row["demSemanaAnt"],
                    row["demPrevista"],
                    row["tempHoy"],
                    row["tempAyer"],
                    row["tempSemanaAnt"],
                ))

            continue

        log.warning(
            "%s (%s): recuperando registros anteriores. Motivo: %s",
            name,
            region_id,
            result.get("reason"),
        )

        try:

            cursor.execute(
                f"""
                SELECT {select_columns}
                FROM `{SCHEMA}`.`{TABLE}`
                WHERE source_id = %s
                """,
                (region_id,),
            )

            previous_rows = cursor.fetchall()

            for previous in previous_rows:

                dataset.append(tuple(
                    previous[column]
                    for column in source_columns
                ))

            log.info(
                "%s (%s): %s registros anteriores conservados",
                name,
                region_id,
                len(previous_rows),
            )

        except mysql.connector.Error as exc:

            log.exception(
                "%s (%s): error recuperando registros anteriores",
                name,
                region_id,
            )

            raise RuntimeError(
                f"No se pudieron recuperar los datos anteriores "
                f"de {name} ({region_id})"
            ) from exc

    return dataset


# ============================================================
# STAGING
# ============================================================


def create_staging(cursor):

    log.info("Preparando tabla staging...")

    # Eliminar staging anterior, si existe.
    cursor.execute(
        f"DROP TABLE IF EXISTS `{SCHEMA}`.`{TABLE_RO}`"
    )

    # Copiar exactamente la estructura de la tabla principal.
    cursor.execute(
        f"""
        CREATE TABLE `{SCHEMA}`.`{TABLE_RO}`
        LIKE `{SCHEMA}`.`{TABLE}`
        """
    )

    # Columnas reales de la tabla principal.
    required_columns = [
        "id",
        "source_id",
        "id_elemento",
        "nombre_region",
        "fecha",
        "fecha_carga",
        "demHoy",
        "demAyer",
        "demSemanaAnt",
        "demPrevista",
        "tempHoy",
        "tempAyer",
        "tempSemanaAnt",
    ]

    validate_table_structure(
        cursor,
        SCHEMA,
        TABLE_RO,
        required_columns,
    )

    log.info(
        "Staging creado y validado correctamente: %s",
        TABLE_RO,
    )


def load_staging(cursor, dataset):

    if not dataset:
        raise RuntimeError(
            "El dataset está vacío. No se modificará la tabla vigente."
        )

    # Esquema real de cammesa_demanda_regional.
    columns = [
        "source_id",
        "id_elemento",
        "nombre_region",
        "fecha",
        "fecha_carga",
        "demHoy",
        "demAyer",
        "demSemanaAnt",
        "demPrevista",
        "tempHoy",
        "tempAyer",
        "tempSemanaAnt",
    ]

    # Validar estructura del dataset antes de insertar.
    for index, row in enumerate(dataset):
        if len(row) != len(columns):
            raise RuntimeError(
                f"Dataset inconsistente: registro {index} tiene "
                f"{len(row)} valores; se esperaban {len(columns)}."
            )

    column_sql = ", ".join(
        f"`{column}`" for column in columns
    )

    placeholders = ", ".join(["%s"] * len(columns))

    update_columns = [
        column for column in columns
        if column not in ("source_id", "fecha")
    ]

    updates = ", ".join(
        f"`{column}` = VALUES(`{column}`)"
        for column in update_columns
    )

    sql = f"""
        INSERT INTO {qualified(SCHEMA, TABLE_RO)}
        ({column_sql})
        VALUES ({placeholders})
        ON DUPLICATE KEY UPDATE
        {updates}
    """

    log.info(
        "Insertando %s registros en staging...",
        len(dataset),
    )

    log.info(
        "Validación OK: %s columnas y %s parámetros por registro.",
        len(columns),
        len(dataset[0]),
    )

    cursor.executemany(sql, dataset)

    log.info("Staging cargado correctamente")


# ============================================================
# HISTÓRICO
# ============================================================

def save_history(cursor, run_id, snapshot_at):

    log.info("Guardando snapshot histórico...")

    history_columns = [
        "run_id",
        "snapshot_at",
        "source_row_id",
        "id_region",
        "id_elemento",
        "nombre_region",
        "id_padre",
        "fecha",
        "fecha_carga",
        "demHoy",
        "demAyer",
        "demSemanaAnt",
        "demPrevista",
        "tempHoy",
        "tempAyer",
        "tempSemanaAnt",
    ]

    insert_columns = ", ".join(
        f"`{column}`" for column in history_columns
    )

    sql = f"""
        INSERT INTO {qualified(SCHEMA, TABLE_HISTORY)}
        ({insert_columns})
        SELECT
            %s,
            %s,
            p.id,
            p.source_id,
            p.id_elemento,
            p.nombre_region,
            r.idPadre,
            p.fecha,
            p.fecha_carga,
            p.demHoy,
            p.demAyer,
            p.demSemanaAnt,
            p.demPrevista,
            p.tempHoy,
            p.tempAyer,
            p.tempSemanaAnt
        FROM {qualified(SCHEMA, TABLE)} p
        LEFT JOIN juanserver_dev.regiones_demanda r
            ON r.id = p.source_id
    """

    cursor.execute(
        sql,
        (run_id, snapshot_at),
    )

    log.info(
        "Snapshot guardado: %s filas",
        cursor.rowcount,
    )



# ============================================================
# SWAP ATÓMICO
# ============================================================

def swap_tables(cursor):

    log.info("Ejecutando swap atómico...")

    cursor.execute(
        f"""
        RENAME TABLE
            {qualified(SCHEMA, TABLE)} TO
            {qualified(SCHEMA, TABLE_TMP)},
            {qualified(SCHEMA, TABLE_RO)} TO
            {qualified(SCHEMA, TABLE)}
        """
    )

    log.info("Swap atómico completado")


def cleanup_tmp(cursor):

    try:

        if table_exists(cursor, SCHEMA, TABLE_TMP):

            cursor.execute(
                f"DROP TABLE {qualified(SCHEMA, TABLE_TMP)}"
            )

            log.info("Tabla temporal anterior eliminada")

    except mysql.connector.Error:

        # El swap ya se completó. No declarar fallida la
        # publicación por un problema de limpieza.
        log.exception(
            "No se pudo eliminar la tabla temporal %s",
            TABLE_TMP,
        )


# ============================================================
# MAIN
# ============================================================

def main():

    run_id = str(uuid.uuid4())
    fecha_carga = now_local()
    snapshot_at = fecha_carga

    connection = None
    cursor = None

    swapped = False

    log.info("=" * 65)
    log.info("INICIO INGESTA CAMMESA REGIONAL")
    log.info("Run ID: %s", run_id)
    log.info("=" * 65)

    try:

        # ----------------------------------------------------
        # Conexión y validación previa
        # ----------------------------------------------------

        connection = connect_db()

        cursor = connection.cursor(
            dictionary=True,
            buffered=True,
        )

        validate_tables(cursor)

        # ----------------------------------------------------
        # Catálogo
        # ----------------------------------------------------

        regions = get_regions(cursor)

        # ----------------------------------------------------
        # Consultas a CAMMESA
        # ----------------------------------------------------

        results = collect_regions(
            regions,
            fecha_carga,
        )

        # ----------------------------------------------------
        # Construcción del dataset
        # ----------------------------------------------------

        dataset = build_dataset(
            cursor,
            regions,
            results,
        )

        log.info(
            "Dataset final: %s registros",
            len(dataset),
        )

        if not dataset:

            raise RuntimeError(
                "No hay registros nuevos ni anteriores para publicar. "
                "La tabla vigente permanece intacta."
            )

        # ----------------------------------------------------
        # Preparar staging
        # ----------------------------------------------------

        if table_exists(cursor, SCHEMA, TABLE_TMP):

            log.warning(
                "Se encontró una tabla temporal de una ejecución anterior"
            )

            cursor.execute(
                f"DROP TABLE {qualified(SCHEMA, TABLE_TMP)}"
            )

        create_staging(cursor)

        load_staging(
            cursor,
            dataset,
        )

        connection.commit()

        # ----------------------------------------------------
        # Guardar histórico antes del swap
        # ----------------------------------------------------

        save_history(
            cursor,
            run_id,
            snapshot_at,
        )

        connection.commit()

        # ----------------------------------------------------
        # Publicación
        # ----------------------------------------------------

        swap_tables(cursor)

        swapped = True

        # ----------------------------------------------------
        # Limpieza posterior
        # ----------------------------------------------------

        cleanup_tmp(cursor)

        connection.commit()

        log.info("=" * 65)
        log.info("INGESTA FINALIZADA CORRECTAMENTE")
        log.info("Run ID: %s", run_id)
        log.info("Registros publicados: %s", len(dataset))
        log.info("=" * 65)

    except Exception as exc:

        log.exception(
            "FALLÓ LA INGESTA: %s",
            exc,
        )

        if connection and connection.is_connected():

            try:
                connection.rollback()
            except mysql.connector.Error:
                log.exception("Error ejecutando rollback")

        if swapped:
            log.warning(
                "El swap ya se había completado. "
                "La tabla principal contiene la nueva publicación."
            )
        else:
            log.warning(
                "No se completó el swap. "
                "La tabla principal vigente no fue reemplazada."
            )

        sys.exit(1)

    finally:

        if cursor:
            try:
                cursor.close()
            except Exception:
                log.exception("Error cerrando cursor")

        if connection and connection.is_connected():
            try:
                connection.close()
            except Exception:
                log.exception("Error cerrando conexión")


if __name__ == "__main__":
    main()
