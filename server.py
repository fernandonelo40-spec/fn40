"""
Servidor central de licenças do WB2 (para hospedar no Render.com, grátis).

Responsabilidades:
  - Fica SEMPRE online lendo o Telegram (comandos /pcs, /liberar, /bloquear,
    /status e cliques de botão).
  - Guarda o estado de cada PC (liberado / bloqueado / pendente) num banco.
  - Responde aos apps WB2:
       POST /checar    {fp}            -> {status}
       POST /registrar {fp, host, ...} -> cria pendente + avisa no Telegram

Assim um /liberar vale NA HORA, mesmo com o PC fechado: quando ele abrir,
já pega a decisão.

Variáveis de ambiente (configure no painel do Render):
  TELEGRAM_TOKEN   token do bot
  TELEGRAM_CHAT_ID seu chat id
  API_KEY          uma senha qualquer, a mesma no wb2.py (protege os endpoints)
  DB_PATH          opcional (padrão: wb2_server.db)
"""

import os
import json
import time
import sqlite3
import threading

from flask import Flask, request, jsonify
import requests

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
API_KEY = os.getenv("API_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "wb2_server.db")

app = Flask(__name__)
_lock = threading.Lock()
_sess = requests.Session()


# ================== BANCO ==================

def _conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _lock, _conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS dispositivos (
                fp TEXT PRIMARY KEY, status TEXT, host TEXT, usuario TEXT,
                visto_em TEXT, decidido_em TEXT
            )
        """)
        c.execute("CREATE TABLE IF NOT EXISTS cfg (chave TEXT PRIMARY KEY, valor TEXT)")


def get_status(fp):
    with _lock, _conn() as c:
        r = c.execute("SELECT status FROM dispositivos WHERE fp=?", (fp,)).fetchone()
        return r["status"] if r else None


def set_status(fp, status, host="", user=""):
    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock, _conn() as c:
        r = c.execute("SELECT host,usuario FROM dispositivos WHERE fp=?", (fp,)).fetchone()
        if r:
            host = host or r["host"]
            user = user or r["usuario"]
        c.execute(
            "INSERT INTO dispositivos (fp,status,host,usuario,visto_em,decidido_em) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(fp) DO UPDATE SET "
            "status=excluded.status, host=excluded.host, usuario=excluded.usuario, "
            "decidido_em=excluded.decidido_em",
            (fp, status, host, user, agora, agora),
        )


def _cfg_get(chave, padrao=None):
    with _lock, _conn() as c:
        r = c.execute("SELECT valor FROM cfg WHERE chave=?", (chave,)).fetchone()
        return r["valor"] if r else padrao


def _cfg_set(chave, valor):
    with _lock, _conn() as c:
        c.execute("INSERT INTO cfg (chave,valor) VALUES (?,?) "
                  "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                  (chave, str(valor)))


# ================== TELEGRAM ==================

def tg(metodo, params, tentativas=4):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{metodo}"
    n = 1 if metodo == "getUpdates" else tentativas
    err = None
    for i in range(n):
        try:
            r = _sess.post(url, data=params, timeout=(5, 35))
            return r.json()
        except Exception as e:
            err = e
            if i < n - 1:
                time.sleep(0.8 * (i + 1))
    raise err


def notificar(texto):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": texto, "parse_mode": "Markdown"})
    except Exception:
        pass


def _teclado(fp):
    return {"inline_keyboard": [[
        {"text": "✅ Liberar", "callback_data": f"lib:{fp}"},
        {"text": "⛔ Bloquear", "callback_data": f"blo:{fp}"},
    ]]}


def enviar_pedido(fp, host, user):
    texto = (f"😏 *Safadinho, tentando copiar, vou contar tudo pro xitão* :/\n\n"
             f"*ID:* `{fp}`\n*PC:* {host}\n*Usuário:* {user}\n\nLibera mesmo assim?")
    try:
        tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": texto,
                           "parse_mode": "Markdown", "reply_markup": json.dumps(_teclado(fp))})
    except Exception:
        pass


def enviar_menu():
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT fp,status,host FROM dispositivos ORDER BY decidido_em DESC").fetchall()]
    if not rows:
        notificar("Nenhum PC registrado ainda.")
        return
    ico = {"liberado": "✅", "bloqueado": "⛔", "pendente": "⌛"}
    notificar(f"📋 {len(rows)} PC(s):")
    for pc in rows:
        st = pc["status"] or "pendente"
        acao = ({"text": "⛔ Bloquear", "callback_data": f"blo:{pc['fp']}"} if st == "liberado"
                else {"text": "✅ Liberar", "callback_data": f"lib:{pc['fp']}"})
        txt = f"{ico.get(st,'•')} *{pc['host'] or 'PC'}*\nID: `{pc['fp']}`\nEstado: *{st.upper()}*"
        try:
            tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": txt, "parse_mode": "Markdown",
                               "reply_markup": json.dumps({"inline_keyboard": [[acao]]})})
        except Exception:
            pass


def _texto_status():
    with _lock, _conn() as c:
        rows = c.execute("SELECT fp,status,host FROM dispositivos ORDER BY decidido_em DESC").fetchall()
    if not rows:
        return "Nenhum PC registrado ainda."
    ico = {"liberado": "✅", "bloqueado": "⛔", "pendente": "⌛"}
    linhas = ["WB2 — PCs:"]
    for r in rows:
        linhas.append(f"{ico.get(r['status'],'•')} `{r['fp']}` {r['host'] or ''} ({r['status']})")
    return "\n".join(linhas)


# ================== LOOP DO TELEGRAM (long polling) ==================

def loop_telegram():
    # registra comandos no menu nativo
    try:
        tg("setMyCommands", {"commands": json.dumps([
            {"command": "pcs", "description": "Menu: liberar/bloquear PCs"},
            {"command": "status", "description": "Lista dos PCs"},
            {"command": "liberar", "description": "Liberar um PC pelo ID"},
            {"command": "bloquear", "description": "Bloquear um PC pelo ID"},
        ])})
    except Exception:
        pass

    offset = _cfg_get("offset")
    offset = int(offset) if offset else None

    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset
            resp = tg("getUpdates", params)
        except Exception as e:
            print("getUpdates erro:", e)
            time.sleep(3)
            continue

        for upd in resp.get("result", []):
            offset = upd["update_id"] + 1
            _cfg_set("offset", offset)
            try:
                _tratar_update(upd)
            except Exception as e:
                print("erro tratando update:", e)


def _tratar_update(upd):
    cb = upd.get("callback_query")
    if cb:
        data = cb.get("data", "")
        try:
            tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
        except Exception:
            pass
        if data.startswith("lib:"):
            set_status(data[4:], "liberado")
        elif data.startswith("blo:"):
            set_status(data[4:], "bloqueado")
        return

    msg = upd.get("message") or upd.get("edited_message") or {}
    texto = (msg.get("text") or "").strip()
    if not texto:
        return
    partes = texto.split()
    cmd = partes[0].lower().lstrip("/").split("@")[0]
    arg = partes[1] if len(partes) > 1 else ""

    if cmd in ("liberar", "bloquear") and arg:
        novo = "liberado" if cmd == "liberar" else "bloqueado"
        set_status(arg, novo)
        notificar(f"{'✅' if novo=='liberado' else '⛔'} `{arg}` agora está *{novo.upper()}*.")
    elif cmd == "status":
        notificar(_texto_status())
    elif cmd in ("pcs", "menu"):
        enviar_menu()
    elif cmd in ("start", "ajuda", "help"):
        notificar("WB2 — /pcs, /status, /liberar <ID>, /bloquear <ID>")


# ================== ENDPOINTS PARA O WB2 ==================

def _auth_ok(req):
    return (not API_KEY) or (req.headers.get("X-API-Key", "") == API_KEY)


@app.route("/")
def home():
    return "WB2 server online", 200


@app.route("/checar", methods=["POST"])
def checar():
    if not _auth_ok(request):
        return jsonify({"erro": "nao autorizado"}), 401
    d = request.get_json(silent=True) or {}
    fp = (d.get("fp") or "").strip()
    if not fp:
        return jsonify({"erro": "fp vazio"}), 400
    st = get_status(fp)
    return jsonify({"status": st})  # None = desconhecido


@app.route("/registrar", methods=["POST"])
def registrar():
    if not _auth_ok(request):
        return jsonify({"erro": "nao autorizado"}), 401
    d = request.get_json(silent=True) or {}
    fp = (d.get("fp") or "").strip()
    host = d.get("host", "")
    user = d.get("user", "")
    if not fp:
        return jsonify({"erro": "fp vazio"}), 400
    st = get_status(fp)
    if st is None:
        set_status(fp, "pendente", host, user)
        enviar_pedido(fp, host, user)
        st = "pendente"
    return jsonify({"status": st})


@app.route("/bloquear_timeout", methods=["POST"])
def bloquear_timeout():
    """Chamado pelo app quando você não respondeu a tempo. Marca bloqueado
    e te avisa no Telegram, com botões para liberar depois."""
    if not _auth_ok(request):
        return jsonify({"erro": "nao autorizado"}), 401
    d = request.get_json(silent=True) or {}
    fp = (d.get("fp") or "").strip()
    host = d.get("host", "")
    user = d.get("user", "")
    if not fp:
        return jsonify({"erro": "fp vazio"}), 400
    set_status(fp, "bloqueado", host, user)
    try:
        tg("sendMessage", {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": (f"⛔ *PC bloqueado por falta de resposta*\n\n"
                     f"*ID:* `{fp}`\n*PC:* {host}\n\nQuer liberar?"),
            "parse_mode": "Markdown",
            "reply_markup": json.dumps(_teclado(fp)),
        })
    except Exception:
        pass
    return jsonify({"status": "bloqueado"})


# inicia o loop do Telegram junto com o servidor
init_db()
if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
    threading.Thread(target=loop_telegram, daemon=True).start()
    print("[SERVER] loop do Telegram iniciado")
else:
    print("[SERVER] AVISO: TELEGRAM_TOKEN/CHAT_ID não configurados")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
