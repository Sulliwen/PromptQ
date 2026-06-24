#!/usr/bin/env python3
# Notification hook — se déclenche quand Claude Code attend l'utilisateur :
# demande de permission d'outil, question interactive, ou entrée restée inactive.
# On marque la session comme « en attente » dans sessions.json pour que l'UI promptq
# puisse alerter (badge + notification navigateur + titre d'onglet).
#
# Pourquoi ça compte : tant qu'une session attend une réponse, le hook Stop ne se
# déclenche pas → queue-flush.py ne dépile rien → la file est gelée sans signal visible.
# No-op silencieux : n'écrit rien sur stdout → n'injecte aucun contexte.
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # promptq.py = dossier parent du hook
try:
    import promptq

    data = json.load(sys.stdin)
    sid = data.get("session_id", "unknown")
    cwd = data.get("cwd", os.getcwd())
    msg = data.get("message", "")
    promptq.set_waiting(sid, msg, cwd)
except Exception:
    pass  # un hook ne doit jamais casser la session
sys.exit(0)
