#!/usr/bin/env python3
# UserPromptSubmit hook — enregistre la session courante (id + cwd + dernier prompt)
# dans .claude/queue/sessions.json, pour que `promptq` sache vers quelle
# session router les prompts mis en file depuis un terminal séparé.
# No-op silencieux : n'écrit rien sur stdout → n'injecte aucun contexte.
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # promptq.py = dossier parent du hook


def block(msg):
    """Empêche le prompt d'atteindre l'agent et renvoie un message à l'utilisateur."""
    print(json.dumps({"decision": "block", "reason": msg}))
    sys.exit(0)


try:
    import promptq

    data = json.load(sys.stdin)
    sid = data.get("session_id", "unknown")
    cwd = data.get("cwd", os.getcwd())
    prompt = (data.get("prompt") or "").strip()

    # Commandes de contrôle « pq: … » — interceptées, l'agent ne les voit jamais.
    if prompt.lower().startswith("pq:"):
        rest = prompt.split(":", 1)[1].strip()
        parts = rest.split(None, 1)
        sub = parts[0].lower() if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""
        if sub == "label":
            promptq.set_label(sid, arg, cwd)
            if arg:
                block(f"🏷️ Session nommée « {arg} ». Depuis un terminal : promptq.py add -s {arg} \"…\"")
            else:
                block("🏷️ Label retiré de cette session.")
        elif sub in ("whoami", "who", "id"):
            rec = promptq.load_sessions().get(sid, {})
            lbl = rec.get("label")
            block(f"🪪 Session {sid}" + (f" — label « {lbl} »" if lbl else " (pas de label ; « pq: label <nom> »)"))
        else:
            block(
                "Commandes pq: « pq: label <nom> » pour nommer cette session, "
                "« pq: whoami » pour voir son id/label."
            )

    # Prompt normal : on enregistre juste la session (no-op silencieux).
    promptq.register(sid, cwd, prompt)
except SystemExit:
    raise
except Exception:
    pass  # un hook ne doit jamais casser la session
sys.exit(0)
