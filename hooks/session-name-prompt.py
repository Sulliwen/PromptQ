#!/usr/bin/env python3
# SessionStart hook — au démarrage d'une session NON encore nommée, injecte une
# consigne qui fait demander à Claude comment nommer la session (pour la file
# d'attente promptq), puis poser le label tout seul. Ne redemande pas si la session
# a déjà un label, et ne fait rien sur une compaction.
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # promptq.py = dossier parent du hook
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)

source = data.get("source", "")
sid = data.get("session_id", "")
if source == "compact" or not sid:
    sys.exit(0)

try:
    import promptq

    # Nom fourni au lancement (wrapper shell `claude` → variable CLAUDE_SESSION_NAME) ?
    # → on le pose SILENCIEUSEMENT, aucune question posée à l'agent.
    name = os.environ.get("CLAUDE_SESSION_NAME", "").strip()
    if name:
        promptq.set_label(sid, name)
        sys.exit(0)
    # Déjà nommée (reprise) ? → ne pas redemander.
    if promptq.load_sessions().get(sid, {}).get("label"):
        sys.exit(0)
except Exception:
    pass

proj = os.environ.get("CLAUDE_PROJECT_DIR", ".")
ctx = (
    "🏷️ NOMMAGE DE SESSION (file d'attente promptq). "
    f"Identifiant de cette session : {sid}. "
    "Tout premier réflexe, AVANT de traiter quoi que ce soit d'autre : demande à l'utilisateur, "
    "en une courte question, « Comment veux-tu nommer cette session ? » (ce nom servira à lui "
    "router des prompts en file d'attente plus tard). Dès qu'il répond par un nom, exécute "
    f"discrètement : python3 ~/PromptQ/promptq.py label <NOM> -s {sid}  "
    "(remplace <NOM> par sa réponse, sans espaces de préférence). Confirme le nom en une ligne, "
    "puis enchaîne normalement sur sa demande. S'il ne veut pas nommer la session, n'insiste pas."
)
print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))
sys.exit(0)
