#!/usr/bin/env python3
"""Copia a Google Drive los PDF que alimentan y produce la app.

Fuente de verdad: Supabase Storage y la tabla recibos.
Destino: Construlab → Proyectos → 1. PROYECTO RIVIERA PARK → Riviera Par App de abonos.
Dentro, una carpeta por apartamento con su contrato, su anexo y sus recibos.

En Railway (y en cualquier servidor) usa la API de Drive con una cuenta de servicio.
En esta Mac, si no hay cuenta de servicio, escribe en la carpeta que sincroniza
Drive para escritorio.

    python3 scripts/respaldo_documentos_drive.py

Variables:
    SUPABASE_URL, SUPABASE_SERVICE_KEY
    GOOGLE_SERVICE_ACCOUNT_JSON   JSON de la cuenta de servicio, en una sola línea
    DRIVE_FOLDER_ID               carpeta del proyecto Riviera. Dentro se crea
                                  "Riviera Par App de abonos". Tiene valor por defecto.
"""
import io
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from supabase import create_client

import utils
from utils import BUCKET, clasificar_documento, obtener_pdf_recibo

# Id de "1. PROYECTO RIVIERA PARK" (Construlab → Proyectos). Ahí se crea la carpeta de la app.
CARPETA_APP = "Riviera Par App de abonos"
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "1ATTQPzvtDORoOqMLsMnSjDVdIatFVIF3")
DRIVE_RAIZ = Path(
    "/Users/daylincortes/Library/CloudStorage/"
    "GoogleDrive-dcortes@construlab.com.pa/"
    "Unidades compartidas/Construlab/Proyectos/"
    "1. PROYECTO RIVIERA PARK"
)
DRIVE_LOCAL = DRIVE_RAIZ / CARPETA_APP
SALTAR = {"sistema", "recibos"}


def _credenciales_supabase():
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_KEY", "")
    if url and key:
        return url, key
    raw = (ROOT / ".streamlit" / "secrets.toml").read_text()
    found = dict(re.findall(r'^(\w+)\s*=\s*"([^"]*)"', raw, re.M))
    return found["url"], found["service_key"]


def _fecha(valor):
    if hasattr(valor, "isoformat") and not isinstance(valor, str):
        return valor
    try:
        return date.fromisoformat(str(valor)[:10])
    except Exception:
        return date.today()


def _listar_storage(sb, folder: str) -> list:
    return utils.reintentar(
        f"listando «{folder}»",
        lambda: sb.storage.from_(BUCKET).list(folder, {"limit": 1000}) or [])


def _apto(unidad: str) -> str:
    """Carpeta del apartamento dentro de Drive. Sin la torre: a la torre la
    separa ya su propia carpeta, a diferencia del bucket de Supabase."""
    return unidad.replace('/', '-').replace(' ', '_')


def _q(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("'", "\\'")


class LocalDestino:
    """Escribe en la carpeta sincronizada de esta Mac."""

    def __init__(self, carpeta: str = CARPETA_APP):
        self.raiz = DRIVE_RAIZ / carpeta

    def _dir(self, unidad: str) -> Path:
        """Carpeta del lote. En Villas del Bosque los lotes viven dentro de
        «Fase 1», «Fase 2» y «Fase 3», así que si la carpeta ya existe ahí se
        usa esa. Crear otra al lado deja al mismo cliente dos veces en Drive y
        es retrabajo para quien revisa."""
        nombre = _apto(unidad)
        directo = self.raiz / nombre
        if directo.exists() or not self.raiz.exists():
            return directo
        for sub in sorted(x for x in self.raiz.iterdir() if x.is_dir()):
            dentro = sub / nombre
            if dentro.exists():
                return dentro
        return directo

    def poner(self, tipo: str, unidad: str, fname: str, data: bytes) -> str:
        dest = self._dir(unidad) / fname
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.stat().st_size == len(data):
            return "igual"
        # Se escribe directo, sin pasar por un .tmp: Drive no deja renombrar sobre
        # un archivo que ya existe cuando el proceso lo lanza launchd de noche.
        dest.write_bytes(data)
        return "copiado"

    def anular_recibo(self, unidad: str, num: int) -> bool:
        carpeta = self._dir(unidad)
        base = f"Recibo_{num}_{unidad.replace('/', '-')}"
        vivo = carpeta / f"{base}.pdf"
        muerto = carpeta / f"{base}_ANULADO.pdf"
        if vivo.exists() and not muerto.exists():
            vivo.rename(muerto)
            return True
        return False


class DriveAPIDestino:
    """Sube por la API de Google Drive. Así Railway no necesita esta Mac."""

    def __init__(self, service, raiz_id: str):
        self.service = service
        self.raiz_id = raiz_id
        self._carpetas = {}
        self._subs = None

    def _buscar(self, nombre: str, parent_id: str, solo_carpeta: bool = False):
        tipo = " and mimeType = 'application/vnd.google-apps.folder'" if solo_carpeta else ""
        consulta = (
            f"name = '{_q(nombre)}' and '{parent_id}' in parents "
            f"and trashed = false{tipo}"
        )
        res = self.service.files().list(
            q=consulta,
            fields="files(id, name, size, mimeType)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            pageSize=10,
        ).execute(num_retries=5)
        files = res.get("files") or []
        return files[0] if files else None

    def _carpeta(self, nombre: str, parent_id: str) -> str:
        clave = (parent_id, nombre)
        if clave in self._carpetas:
            return self._carpetas[clave]
        ya = self._buscar(nombre, parent_id, solo_carpeta=True)
        if ya:
            self._carpetas[clave] = ya["id"]
            return ya["id"]
        creado = self.service.files().create(
            body={
                "name": nombre,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            fields="id",
            supportsAllDrives=True,
        ).execute(num_retries=5)
        self._carpetas[clave] = creado["id"]
        return creado["id"]

    def _subcarpetas(self) -> list:
        """Las carpetas que cuelgan de la raíz: en Villas son las fases."""
        if self._subs is None:
            r = self.service.files().list(
                q=(f"'{self.raiz_id}' in parents and trashed = false "
                   f"and mimeType = 'application/vnd.google-apps.folder'"),
                fields="files(id,name)", pageSize=200,
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute(num_retries=5)
            self._subs = [f["id"] for f in r.get("files", [])]
        return self._subs

    def _dir(self, unidad: str) -> str:
        """Carpeta del lote. Si el equipo la tiene dentro de una subcarpeta
        —en Villas los lotes van dentro de «Fase 1», «Fase 2» y «Fase 3»— se
        usa esa. Crear otra en la raíz deja al mismo cliente duplicado."""
        nombre = _apto(unidad)
        clave = (self.raiz_id, nombre)
        if clave in self._carpetas:
            return self._carpetas[clave]
        if not self._buscar(nombre, self.raiz_id, solo_carpeta=True):
            for sub in self._subcarpetas():
                dentro = self._buscar(nombre, sub, solo_carpeta=True)
                if dentro:
                    self._carpetas[clave] = dentro["id"]
                    return dentro["id"]
        return self._carpeta(nombre, self.raiz_id)

    def poner(self, tipo: str, unidad: str, fname: str, data: bytes) -> str:
        from googleapiclient.http import MediaIoBaseUpload

        parent = self._dir(unidad)
        # Los comprobantes pueden ser una foto del banco, no siempre un PDF.
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=utils._mime(fname), resumable=False)
        ya = self._buscar(fname, parent)
        if ya and int(ya.get("size") or 0) == len(data):
            return "igual"
        if ya:
            self.service.files().update(
                fileId=ya["id"],
                media_body=media,
                supportsAllDrives=True,
            ).execute(num_retries=5)
        else:
            self.service.files().create(
                body={"name": fname, "parents": [parent]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            ).execute(num_retries=5)
        return "copiado"

    def anular_recibo(self, unidad: str, num: int) -> bool:
        parent = self._dir(unidad)
        base = f"Recibo_{num}_{unidad.replace('/', '-')}"
        vivo = self._buscar(f"{base}.pdf", parent)
        muerto = self._buscar(f"{base}_ANULADO.pdf", parent)
        if vivo and not muerto:
            self.service.files().update(
                fileId=vivo["id"],
                body={"name": f"{base}_ANULADO.pdf"},
                supportsAllDrives=True,
            ).execute(num_retries=5)
            return True
        return False


def _destino(carpeta: str = CARPETA_APP, raiz: str = DRIVE_FOLDER_ID):
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    ruta = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if not raw and ruta:
        raw = Path(ruta).read_text()
    if raw:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        info = json.loads(raw)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive"]
        )
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        if not raiz:
            return None      # al robot no le han compartido esa carpeta
        destino = DriveAPIDestino(service, raiz)
        destino.raiz_id = destino._carpeta(carpeta, raiz)
        return destino
    if DRIVE_LOCAL.parent.exists():
        return LocalDestino(carpeta)
    print(
        "Falta GOOGLE_SERVICE_ACCOUNT_JSON. En Railway esa variable es obligatoria: "
        "el servidor no ve la carpeta de Drive de la Mac.",
        flush=True,
    )
    return None


def main() -> int:
    url, key = _credenciales_supabase()
    sb = create_client(url, key)
    utils.configurar_cliente(sb)

    fallaron = []
    for pid, info in utils.PROYECTOS.items():
        destino = _destino(info["drive"], info["raiz"])
        if destino is None:
            print(f"\n--- {utils.etiqueta_proyecto(pid)}: sin carpeta de Drive todavia", flush=True)
            continue
        nombre = utils.etiqueta_proyecto(pid)
        print(f"\n--- {nombre} · {info['drive']}", flush=True)
        try:
            _respaldar(sb, destino, info["db"])
        except Exception as e:
            fallaron.append((nombre, f"{type(e).__name__}: {e}"))
            print(f"  NO SE PUDO RESPALDAR: {type(e).__name__}: {e}", flush=True)

    if fallaron:
        print("\nATENCION: hoy no se pudieron respaldar los documentos de:", flush=True)
        for nombre, motivo in fallaron:
            print(f"   - {nombre}: {motivo}", flush=True)
        return 1
    return 0


def _respaldar(sb, destino, proyecto: str) -> None:
    # En el bucket, Torre 1 no lleva prefijo; las demás sí, porque los números
    # de apartamento se repiten entre torres.
    prefijo = "" if proyecto == "riviera-park-2" else proyecto

    copiados = {"contrato": 0, "anexo": 0, "recibo": 0, "comprobante": 0}
    iguales = {"contrato": 0, "anexo": 0, "recibo": 0, "comprobante": 0}
    omitidos = 0
    sin_copiar = []

    for item in _listar_storage(sb, prefijo):
        nombre = item.get("name") or ""
        if not nombre or nombre in SALTAR or item.get("metadata") is not None:
            continue
        if not prefijo and nombre in {p["db"] for p in utils.PROYECTOS.values()}:
            continue      # la carpeta de otra torre, no un apartamento de esta
        ruta = f"{prefijo}/{nombre}" if prefijo else nombre
        for archivo in _listar_storage(sb, ruta):
            fname = archivo.get("name") or ""
            if not fname or fname.startswith(".") or archivo.get("metadata") is None:
                continue
            tipo = clasificar_documento(fname)
            if not tipo:
                omitidos += 1
                continue
            try:
                data = utils.reintentar(
                    f"bajando «{fname}»",
                    lambda: sb.storage.from_(BUCKET).download(f"{ruta}/{fname}"),
                    intentos=3)
            except Exception as e:
                # Se anota y se sigue: perder una copia es malo, pero dejar sin
                # respaldo a los otros 70 apartamentos es mucho peor.
                sin_copiar.append(f"{ruta}/{fname} ({type(e).__name__})")
                continue
            resultado = destino.poner(tipo, nombre, fname, data)
            if resultado == "copiado":
                copiados[tipo] += 1
            else:
                iguales[tipo] += 1

    emitidos = utils.reintentar("leyendo los recibos emitidos", lambda: (
        sb.table("recibos").select("*").eq("estado", "emitido")
          .eq("proyecto", proyecto).limit(2000).execute().data) or [])
    for r in emitidos:
        unidad = r.get("unidad") or "sin-unidad"
        num = r["num"]
        pdf = obtener_pdf_recibo(
            num=num,
            unidad=unidad,
            nombre=r.get("nombre") or "",
            desc=r.get("desc") or "",
            monto=float(r.get("monto") or 0),
            fecha_pago=_fecha(r.get("fecha")),
            forma_pago=r.get("forma") or "Transferencia",
        )
        fname = f"Recibo_{num}_{unidad.replace('/', '-')}.pdf"
        resultado = destino.poner("recibo", unidad, fname, pdf)
        if resultado == "copiado":
            copiados["recibo"] += 1
        else:
            iguales["recibo"] += 1

    anulados = utils.reintentar("leyendo los recibos anulados", lambda: (
        sb.table("recibos").select("num,unidad").eq("estado", "anulado")
          .eq("proyecto", proyecto).limit(2000).execute().data) or [])
    renombrados = 0
    for r in anulados:
        if destino.anular_recibo(r.get("unidad") or "sin-unidad", r["num"]):
            renombrados += 1

    print(
        "  listo.",
        f"contratos nuevos {copiados['contrato']} (ya estaban {iguales['contrato']}),",
        f"anexos nuevos {copiados['anexo']} (ya estaban {iguales['anexo']}),",
        f"recibos nuevos {copiados['recibo']} (ya estaban {iguales['recibo']}),",
        f"comprobantes nuevos {copiados['comprobante']} (ya estaban {iguales['comprobante']}),",
        f"anulados renombrados {renombrados},",
        f"otros adjuntos sin copiar {omitidos}.",
        flush=True,
    )
    if sin_copiar:
        print(f"  OJO: {len(sin_copiar)} documento(s) no se pudieron bajar hoy:",
              flush=True)
        for x in sin_copiar[:10]:
            print(f"     - {x}", flush=True)
        if len(sin_copiar) > 10:
            print(f"     ...y {len(sin_copiar) - 10} más.", flush=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        utils.configurar_cliente(None)
