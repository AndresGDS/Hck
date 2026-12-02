"""MODO DEMO: corre toda la app SIN credenciales de pey para verla funcionar.

- Los cobros son SIMULADOS (un "pey de mentira" en memoria); aparece un botón "Simular que ya pagué".
- Se carga historial SINTÉTICO para ver pronóstico y sugerencias de promoción.
- Si hay un LLM configurado (LLM_PROVIDER=ollama o GEMINI_API_KEY) se usa; si no, un asistente DE REGLAS (no es IA real)
  para que el chat y las preguntas del dueño se puedan ver.

Uso (PowerShell):   python -m scripts.demo        →  http://127.0.0.1:8000   (panel: /panel, token: demo)
"""
import argparse
import base64
import json
import os
import re
import time
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import uvicorn
from fastapi import HTTPException
from sqlalchemy import select
from standardwebhooks import Webhook

from app.config import Settings
from app.db import Base, crear_engine, crear_session_factory
from app.ia.llm import LLMBase, crear_llm
from app.main import crear_app
from app.models import Cita, Cobro
from app.pey import ClientePey, PushCreado, QrCreado
from app.seed import sembrar_demo
from app.servicios import agenda
from scripts.generar_historial import generar

SECRETO = "whsec_" + base64.b64encode(b"secreto-solo-para-la-demo-0123456789").decode()
TOKEN = "demo"


class PeyDemo(ClientePey):
    """Cobros simulados en memoria. La verificación de firmas es la REAL (Standard Webhooks)."""

    def __init__(self) -> None:
        super().__init__("https://pey.invalid", "demo", SECRETO)
        self._n = 0

    def crear_qr(self, monto_cts, concepto, num_ref, expiracion_seg):
        self._n += 1
        qr_id = f"IDCDEMO{self._n:06d}"
        return QrCreado(id=qr_id, qr_string=json.dumps({"TYP": 1, "v": "01", "IDC": qr_id, "demo": True}))

    def crear_push(self, monto_cts, telefono, concepto, num_ref, expiracion_seg):
        self._n += 1
        return PushCreado(transaction_id=f"01TXDEMO{self._n:018d}", codi_id="1" * 20)

    def transacciones_de_qr(self, qr_id):
        return []

    def transaccion(self, transaction_id):
        return None


class AsistenteDeReglas(LLMBase):
    """NO es IA: reglas simples con el mismo formato de herramientas, solo para poder ver el chat sin un modelo."""

    def generar(self, sistema, prompt, temperatura=0.3):
        return prompt.split("Texto base:\n", 1)[-1].split("\n\nReescríbelo.", 1)[0]

    def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
        nombres = {h["name"] for h in herramientas}
        ult = contenidos[-1]["parts"][0]
        if "functionResponse" in ult:
            return {"role": "model", "parts": [{"text": "Aquí está lo que encontré. ¿Te sirve?" if "consultar_servicios" not in nombres else "Perfecto, revisa tu cita abajo."}]}
        usuario = " ".join(c["parts"][0].get("text", "") for c in contenidos if c["role"] == "user" and "text" in c["parts"][0]).lower()
        if "preparar_reserva" in nombres:
            return self._chat(usuario)
        for clave, herr in (("pico", "horas_pico"), ("lleno", "horas_pico"), ("flojo", "horas_pico"), ("show", "no_shows"), ("llega", "no_shows"),
                            ("promo", "efecto_promociones"), ("servicio", "servicios_top"), ("gan", "resumen_periodo"), ("ingres", "resumen_periodo")):
            if clave in usuario:
                return {"role": "model", "parts": [{"functionCall": {"name": herr, "args": {}}}]}
        return {"role": "model", "parts": [{"text": "En modo demo solo respondo sobre ganancias, horas pico, no shows, servicios y promociones."}]}

    def _chat(self, t: str):
        from datetime import datetime
        hoy = agenda.ahora_local(Settings(pey_webhook_secret="x", pey_api_key="x", admin_token="x")).date()
        serv = 1 if "corte y barba" not in t and "barba" not in t else (3 if "corte y barba" in t else 2)
        if "color" in t:
            serv = 4
        m = re.search(r"\d{4}-\d{2}-\d{2}", t)
        dia = datetime.strptime(m.group(), "%Y-%m-%d").date() if m else (hoy + timedelta(days=2 if "pasado" in t else 1)) if "mañana" in t else None
        h = re.search(r"\b(\d{1,2}):(\d{2})\b", t)
        h2 = re.search(r"\b(\d{1,2})\s*(am|pm|hrs|h)\b", t)
        hora = f"{int(h.group(1)):02d}:{h.group(2)}" if h else (f"{(int(h2.group(1)) % 12) + (12 if h2.group(2) == 'pm' else 0):02d}:00" if h2 else None)
        mail = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", t)
        nom = re.search(r"(?:soy|me llamo)\s+([a-záéíóúñ]+)", t)
        faltan = [x for x, v in (("qué día (por ejemplo «mañana» o 2026-12-05)", dia), ("a qué hora", hora), ("tu nombre (di «soy ...»)", nom), ("tu correo o teléfono", mail)) if not v]
        if faltan:
            return {"role": "model", "parts": [{"text": "Para apartar tu cita me falta saber " + ", ".join(faltan) + "."}]}
        return {"role": "model", "parts": [{"functionCall": {"name": "preparar_reserva", "args": {
            "servicio_id": serv, "fecha": dia.isoformat(), "hora": hora, "nombre": nom.group(1).title(), "contacto": mail.group()}}}]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--puerto", type=int, default=8000)
    ap.add_argument("--hold", type=int, default=600, help="Segundos para pagar antes de que el horario se libere")
    args = ap.parse_args()

    ruta = Path("demo.db")
    ruta.unlink(missing_ok=True)
    settings = Settings(
        database_url=f"sqlite:///./{ruta}", pey_webhook_secret=SECRETO, pey_api_key="demo", admin_token=TOKEN,
        hold_seconds=args.hold, tareas_activas=True,
    )
    engine = crear_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = crear_session_factory(engine)
    with factory() as db:
        sembrar_demo(db)
        n = generar(db, settings, semanas=settings.promo_semanas_historial)
    llm = crear_llm(settings)
    app = crear_app(settings=settings, pey=PeyDemo(), session_factory=factory, llm=llm or AsistenteDeReglas())

    @app.get("/demo/estado")
    def demo_estado():
        return {"demo": True, "ia_real": llm is not None}

    @app.post("/demo/pagar/{codigo}")
    def demo_pagar(codigo: str):
        with factory() as db:
            cita = db.scalar(select(Cita).where(Cita.codigo == codigo))
            cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id)) if cita else None
            if cobro is None or not cobro.qr_id:
                raise HTTPException(404, "No hay un QR pendiente para esa cita.")
            monto, qr_id = cobro.monto_cts / 100, cobro.qr_id
        cuerpo = json.dumps({"type": "codi.qr.payment_received", "amount": monto, "apiKeyId": "demo", "codiQrId": qr_id, "concept": "demo",
                             "datePaid": int(time.time()), "numRef": "0", "transactionId": f"01TXDEMO{uuid.uuid4().hex[:18].upper()}", "metadata": {}}).encode()
        wid, ts = f"msg_{uuid.uuid4().hex}", __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        firma = Webhook(SECRETO).sign(wid, ts, cuerpo)
        r = httpx.post(f"http://127.0.0.1:{args.puerto}/webhooks/pey", content=cuerpo, timeout=10, headers={
            "webhook-id": wid, "webhook-timestamp": str(int(ts.timestamp())), "webhook-signature": firma, "content-type": "application/json"})
        return {"webhook": r.status_code, **r.json()}

    print(f"\n  MODO DEMO — cobros simulados · {n} citas de ejemplo · IA: {'real (' + settings.llm_proveedor + ')' if llm else 'asistente de reglas (no es IA)'}")
    print(f"  Clientes : http://127.0.0.1:{args.puerto}/")
    print(f"  Panel    : http://127.0.0.1:{args.puerto}/panel   (token: {TOKEN})\n")
    uvicorn.run(app, host="127.0.0.1", port=args.puerto, log_level="warning")


if __name__ == "__main__":
    main()
