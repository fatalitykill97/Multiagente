import os
import time
from flask import Flask, request, jsonify, render_template
from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient
from azure.core.exceptions import HttpResponseError

app = Flask(__name__, template_folder="templates", static_folder="static")

# Configurar Azure client: asegúrate de tener AZURE_AI_ENDPOINT en env
project_client = AIProjectClient(
    endpoint=os.environ.get("AZURE_AI_ENDPOINT"),
    credential=DefaultAzureCredential()
)

# Pon aquí tu agente
AGENT_ID = "asst_maUT8KhBfVgHzLJAWyt5uFLd"

# Guarda hilos en memoria por session_id (simple, no persistente)
threads = {}

# ----------------- helpers -----------------
def safe_create_message(thread_id, user_message):
    """
    Crea un mensaje con el formato que suele pedir el SDK:
    content = [{"type": "text", "text": "..."}]
    """
    return project_client.agents.messages.create(
        thread_id=thread_id,
        role="user",
        content=[{"type": "text", "text": user_message}],
    )

def list_messages(thread_id):
    """Intenta listar mensajes con variantes del SDK."""
    try:
        # variante más común que hemos usado antes
        return list(project_client.agents.messages.list(thread_id))
    except Exception:
        try:
            # otra variante si la API está expuesta en threads.messages
            return list(project_client.agents.threads.messages.list(thread_id=thread_id))
        except Exception:
            # si falla, re-lanzamos la excepción
            raise

def extract_text_from_block(block):
    """
    Extrae texto de un 'block' que puede ser dict u objeto.
    Maneja estructuras comunes: {'type':'text','text': {'value': '...'}} o {'type':'text','text':'...'}
    """
    # si es objeto con attributes
    try:
        # block could be object with attributes .type, .text
        btype = getattr(block, "type", None)
        if btype is None:
            btype = block.get("type") if isinstance(block, dict) else None
    except Exception:
        btype = None

    # Try several patterns to get text
    # 1) block['text']['value'] or block['text'] (dict or str)
    if isinstance(block, dict):
        text_field = block.get("text")
        if isinstance(text_field, dict):
            for key in ("value", "text", "content"):
                v = text_field.get(key)
                if v:
                    return v
        elif isinstance(text_field, str):
            return text_field
    else:
        # object style
        text_attr = getattr(block, "text", None)
        if isinstance(text_attr, str):
            return text_attr
        if hasattr(text_attr, "get"):
            # maybe dict-like
            for key in ("value", "text", "content"):
                v = text_attr.get(key)
                if v:
                    return v
        # maybe nested object with .value
        val = getattr(text_attr, "value", None)
        if isinstance(val, str):
            return val

    # fallback: try 'content' key which sometimes appears
    if isinstance(block, dict):
        content_field = block.get("content")
        if isinstance(content_field, str):
            return content_field

    # nothing extracted
    return None

def get_last_assistant_text_from_messages(messages):
    """
    Recibe la lista de mensajes (posiblemente objetos) y devuelve el texto
    del último mensaje cuyo role == 'assistant'.
    """
    # ensure we iterate from newest to oldest
    try:
        msgs_sorted = sorted(messages, key=lambda m: getattr(m, "created_at", None) or m.get("created_at", None))
    except Exception:
        msgs_sorted = messages

    for m in reversed(msgs_sorted):
        role = getattr(m, "role", None) or (m.get("role") if isinstance(m, dict) else None)
        if role == "assistant":
            content = getattr(m, "content", None) or (m.get("content") if isinstance(m, dict) else None)
            if not content:
                continue
            # content could be list of blocks
            for block in content:
                txt = extract_text_from_block(block)
                if txt:
                    return txt
    return None

# -------------- routes -----------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/send_message", methods=["POST"])
def send_message():
    payload = request.get_json(force=True)
    message = payload.get("message") or ""
    session_id = payload.get("session_id") or "default"

    if not message.strip():
        return jsonify({"reply": "[Mensaje vacío]"}), 400

    # crear thread si no existe para esta session
    if session_id not in threads:
        th = project_client.agents.threads.create()
        thread_id = th.id
        threads[session_id] = thread_id
    else:
        thread_id = threads[session_id]

    try:
        # 1) enviar mensaje del usuario (formato requerido)
        safe_create_message(thread_id, message)

        # 2) intentar create_and_process (si existe, es lo más simple)
        run_obj = None
        try:
            run_obj = project_client.agents.runs.create_and_process(thread_id=thread_id, agent_id=AGENT_ID)
        except AttributeError:
            # create_and_process no existe -> crear run y hacer polling
            run = project_client.agents.runs.create(thread_id=thread_id, agent_id=AGENT_ID)
            # polling
            timeout = 30.0  # segundos máximo
            poll_interval = 0.5
            waited = 0.0
            while True:
                time.sleep(poll_interval)
                waited += poll_interval
                try:
                    run_status = project_client.agents.runs.get(thread_id=thread_id, run_id=run.id)
                    status = getattr(run_status, "status", None) or (run_status.get("status") if isinstance(run_status, dict) else None)
                    if status in ("succeeded", "failed", "cancelled"):
                        break
                except Exception:
                    # si falla get, continuar hasta timeout
                    pass
                if waited >= timeout:
                    break

        # 3) obtener mensajes del thread y extraer última respuesta del assistant
        messages = list_messages(thread_id)
        reply = get_last_assistant_text_from_messages(messages)
        if not reply:
            # fallback: intentar extraer desde run_obj si existe y tiene output
            if run_obj:
                # try a few patterns
                out = getattr(run_obj, "output", None) or getattr(run_obj, "result", None) or (run_obj.to_dict() if hasattr(run_obj, "to_dict") else None)
                if out:
                    # out can be list or dict
                    try:
                        # try to extract any text fields
                        if isinstance(out, dict):
                            # walk dict
                            import json
                            out_s = json.dumps(out)
                            reply = out_s[:4000]
                        elif isinstance(out, (list, tuple)):
                            # join text-like elements
                            pieces = []
                            for item in out:
                                txt = None
                                if isinstance(item, dict):
                                    txt = extract_text_from_block(item)
                                else:
                                    txt = str(item)
                                if txt:
                                    pieces.append(txt)
                            reply = "\n".join(pieces) if pieces else None
                        else:
                            reply = str(out)
                    except Exception:
                        reply = None

        if not reply:
            reply = "[El agente no devolvió texto]"

        return jsonify({"reply": reply})

    except HttpResponseError as h:
        return jsonify({"reply": f"[Error Azure] {h.message}"}), 500
    except Exception as e:
        return jsonify({"reply": f"[Error interno] {str(e)}"}), 500


if __name__ == "__main__":
    # DEBUG: set FLASK_ENV=development or run directly
    app.run(host="0.0.0.0", port=5000, debug=True)
