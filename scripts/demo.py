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
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from standardwebhooks import Webhook

from app.config import Settings
from app.db import Base, crear_engine, crear_session_factory
from app.ia.llm import LLMBase, crear_llm
from app.main import crear_app
from app.models import Cita, Cobro
from app.pey import ClientePey, PushCreado, QrCreado
from app.models import TelegramChat
from app.seed import sembrar_demo
from app.telegram.cliente import TelegramBase
from app.servicios import agenda
from scripts.generar_historial import generar

SECRETO = "whsec_" + base64.b64encode(b"secreto-solo-para-la-demo-0123456789").decode()
TOKEN = os.environ.get("DEMO_TOKEN", "demo")  # para compartir por ngrok: define DEMO_TOKEN con algo largo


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


class TelegramDemo(TelegramBase):
    """Telegram de mentira: guarda los mensajes del bot para mostrarlos en /demo/telegram (el bot real es el mismo código)."""

    def __init__(self) -> None:
        self.msgs: list[dict] = []
        self._n = 0

    def _add(self, **kw) -> int:
        self._n += 1
        self.msgs.append({"id": self._n, "quien": "bot", **kw})
        return self._n

    def usuario(self): return "aparta_demo_bot"
    def enviar(self, chat_id, texto, botones=None): return self._add(texto=texto, botones=botones)
    def enviar_foto(self, chat_id, png, pie=""): return self._add(texto=pie, foto=base64.b64encode(png).decode())
    def quitar_botones(self, chat_id, message_id):
        for m in self.msgs:
            if m["id"] == message_id:
                m["botones"] = None
    def responder_callback(self, callback_id, texto=""): pass
    def actualizaciones(self, offset, espera_seg=20): time.sleep(1); return []
    def configurar_webhook(self, url, secreto): pass


PAGINA_TELEGRAM = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Telegram (demo)</title>
<style>body{margin:0;font:15px system-ui,sans-serif;background:#e8eef4;display:flex;justify-content:center}#w{width:420px;max-width:100%;height:100vh;display:flex;flex-direction:column;background:#dfe9f2}
h1{margin:0;padding:12px 16px;background:#5b9bd5;color:#fff;font-size:16px}#c{flex:1;overflow:auto;padding:12px;display:flex;flex-direction:column;gap:8px}
.m{max-width:85%;padding:8px 12px;border-radius:14px;white-space:pre-wrap;word-wrap:break-word}.bot{background:#fff;align-self:flex-start}.yo{background:#cfe9ff;align-self:flex-end}
.m img{width:100%;border-radius:8px;margin-bottom:6px}.b{display:flex;gap:6px;margin-top:8px}.b button{flex:1;border:0;border-radius:10px;padding:8px;background:#e3f0fb;color:#2b6cb0;font-weight:700;cursor:pointer}
form{display:flex;gap:6px;padding:10px;background:#fff}input{flex:1;border:1px solid #ccd;border-radius:20px;padding:10px 14px;font:inherit}form button,#pago{border:0;border-radius:20px;padding:10px 16px;background:#5b9bd5;color:#fff;font-weight:700;cursor:pointer}
#pago{margin:0 10px 10px;background:#4caf84}small{display:block;text-align:center;color:#678;padding:4px}</style>
<div id=w><h1>Aparta (Telegram simulado)</h1><small>Mismo bot que el real. Prueba: «cobra $45 al 5512345678», «cobra 30 por shampoo», «qué hay hoy»</small><div id=c></div>
<button id=pago>Simular que el cliente pagó el último cobro</button><form id=f><input id=t placeholder="Escribe una orden..." autocomplete=off><button>Enviar</button></form></div>
<script>let desde=0;const c=document.getElementById("c");
function pinta(m){const d=document.createElement("div");d.className="m "+m.quien;d.id="m"+m.id;if(m.foto){const i=document.createElement("img");i.src="data:image/png;base64,"+m.foto;d.append(i)}
d.append(document.createTextNode(m.texto||""));if(m.botones){const b=document.createElement("div");b.className="b";m.botones[0].forEach(([t,dat])=>{const x=document.createElement("button");x.textContent=t;x.onclick=()=>fetch("/demo/tg/boton",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({data:dat,mid:m.id})}).then(sondea);b.append(x)});d.append(b)}
const ya=document.getElementById(d.id);if(ya)ya.replaceWith(d);else c.append(d);c.scrollTop=c.scrollHeight}
async function sondea(){const r=await (await fetch("/demo/tg/mensajes?desde=0")).json();r.forEach(m=>{if(m.id>desde)desde=m.id;pinta(m)})}
document.getElementById("f").onsubmit=async e=>{e.preventDefault();const t=document.getElementById("t");if(!t.value.trim())return;pinta({id:"y"+Date.now(),quien:"yo",texto:t.value});
await fetch("/demo/tg/enviar",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({texto:t.value})});t.value="";sondea()};
document.getElementById("pago").onclick=async()=>{const r=await fetch("/demo/pagar-ultimo",{method:"POST"});if(!r.ok)alert("No hay un cobro con QR pendiente.")};
sondea();setInterval(sondea,1500)</script>"""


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
    tg = TelegramDemo()
    with factory() as db:
        db.add(TelegramChat(chat_id="1"))  # el chat simulado ya viene vinculado
        db.commit()
    app = crear_app(settings=settings, pey=PeyDemo(), session_factory=factory, llm=llm or AsistenteDeReglas(), telegram=tg)
    contador = {"u": 100}

    def _update(**kw) -> dict:
        contador["u"] += 1
        return {"update_id": contador["u"], **kw}

    @app.get("/demo/telegram", response_class=HTMLResponse)
    def demo_telegram():
        return PAGINA_TELEGRAM

    @app.get("/demo/tg/mensajes")
    def demo_tg_mensajes(desde: int = 0):
        return tg.msgs[-60:]

    @app.post("/demo/tg/enviar")
    def demo_tg_enviar(cuerpo: dict):
        app.state.bot.manejar(_update(message={"chat": {"id": 1, "type": "private"}, "text": str(cuerpo.get("texto", ""))[:500]}))
        return {"ok": True}

    @app.post("/demo/tg/boton")
    def demo_tg_boton(cuerpo: dict):
        app.state.bot.manejar(_update(callback_query={"id": "cb", "data": str(cuerpo.get("data", "")), "message": {"chat": {"id": 1}, "message_id": int(cuerpo.get("mid", 0))}}))
        return {"ok": True}

    @app.get("/demo/estado")
    def demo_estado():
        return {"demo": True, "ia_real": llm is not None}

    def _simular_webhook(qr_id: str, monto: float) -> dict:
        cuerpo = json.dumps({"type": "codi.qr.payment_received", "amount": monto, "apiKeyId": "demo", "codiQrId": qr_id, "concept": "demo",
                             "datePaid": int(time.time()), "numRef": "0", "transactionId": f"01TXDEMO{uuid.uuid4().hex[:18].upper()}", "metadata": {}}).encode()
        wid, ts = f"msg_{uuid.uuid4().hex}", __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        firma = Webhook(SECRETO).sign(wid, ts, cuerpo)
        r = httpx.post(f"http://127.0.0.1:{args.puerto}/webhooks/pey", content=cuerpo, timeout=10, headers={
            "webhook-id": wid, "webhook-timestamp": str(int(ts.timestamp())), "webhook-signature": firma, "content-type": "application/json"})
        return {"webhook": r.status_code, **r.json()}

    @app.post("/demo/pagar/{codigo}")
    def demo_pagar(codigo: str):
        with factory() as db:
            cita = db.scalar(select(Cita).where(Cita.codigo == codigo))
            cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id, Cobro.tipo == "anticipo")) if cita else None
            if cobro is None or not cobro.qr_id:
                raise HTTPException(404, "No hay un QR pendiente para esa cita.")
            monto, qr_id = cobro.monto_cts / 100, cobro.qr_id
        return _simular_webhook(qr_id, monto)

    @app.post("/demo/pagar-cobro/{cobro_id}")
    def demo_pagar_cobro(cobro_id: int):
        """Simula que el cliente pagó un cobro del dueño (saldo o extra)."""
        with factory() as db:
            cobro = db.get(Cobro, cobro_id)
            if cobro is None or cobro.tipo == "anticipo" or not cobro.qr_id:
                raise HTTPException(404, "No hay un QR pendiente para ese cobro.")
            monto, qr_id = cobro.monto_cts / 100, cobro.qr_id
        return _simular_webhook(qr_id, monto)

    @app.post("/demo/pagar-ultimo")
    def demo_pagar_ultimo():
        """Simula que el cliente pagó el último cobro con QR creado por el dueño (panel o Telegram)."""
        with factory() as db:
            cobro = db.scalar(select(Cobro).where(Cobro.tipo != "anticipo", Cobro.estado == "pendiente", Cobro.qr_id.is_not(None)).order_by(Cobro.id.desc()))
            if cobro is None:
                raise HTTPException(404, "No hay un cobro con QR pendiente.")
            monto, qr_id = cobro.monto_cts / 100, cobro.qr_id
        return _simular_webhook(qr_id, monto)

    print(f"\n  MODO DEMO — cobros simulados · {n} citas de ejemplo · IA: {'real (' + settings.llm_proveedor + ')' if llm else 'asistente de reglas (no es IA)'}")
    print(f"  Clientes : http://127.0.0.1:{args.puerto}/")
    print(f"  Panel    : http://127.0.0.1:{args.puerto}/panel   (token: {TOKEN})")
    print(f"  Telegram : http://127.0.0.1:{args.puerto}/demo/telegram   (bot simulado, ya vinculado)\n")
    uvicorn.run(app, host="127.0.0.1", port=args.puerto, log_level="warning")


if __name__ == "__main__":
    main()
