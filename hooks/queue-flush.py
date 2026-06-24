#!/usr/bin/env python3
# Stop hook — se déclenche quand l'agent principal a TERMINÉ sa réponse (pas entre
# deux phases planifiées). S'il reste un prompt en file pour cette session, on le
# dépile (FIFO) et on bloque l'arrêt en réinjectant le prompt comme nouvelle requête.
#
# On IGNORE volontairement `stop_hook_active` : le blocage est conditionnel à une file
# non vide et chaque pop retire un élément, donc la boucle se termine d'elle-même
# (bornée par la taille de la file). C'est un cas sûr, pas un blocage inconditionnel.
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # promptq.py = dossier parent du hook
try:
    import promptq

    data = json.load(sys.stdin)
    sid = data.get("session_id", "unknown")
    cwd = data.get("cwd", os.getcwd())
    promptq.clear_waiting(sid)  # la session a fini sa réponse → plus en attente
    text = promptq.pop(sid)
    if not text:
        promptq.set_idle(sid, cwd)  # tour fini + file vide → session inactive/disponible
        sys.exit(0)  # file vide → arrêt normal

    promptq.clear_idle(sid)  # un prompt repart en traitement → plus inactive
    remaining = len(promptq.list_files(sid))
    tail = f" (encore {remaining} en file après celle-ci)" if remaining else ""
    reason = (
        "📨 Instruction mise en file d'attente par l'utilisateur PENDANT ta tâche précédente "
        "(via promptq). Cette tâche précédente est maintenant terminée. Traite ceci "
        f"comme une NOUVELLE requête utilisateur à part entière{tail} :\n\n{text}"
    )
    print(json.dumps({"decision": "block", "reason": reason}))
except Exception:
    sys.exit(0)  # en cas de pépin, laisser l'agent s'arrêter normalement
