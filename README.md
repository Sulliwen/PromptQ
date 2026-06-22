# promptq

File d'attente de prompts par session Claude Code — **générique et cross-projet**.

Permet d'empiler des prompts *depuis un terminal séparé ou une interface web* pendant qu'une
session Claude Code travaille. Les prompts ne sont injectés que lorsque l'agent a réellement
**terminé** sa tâche en cours (hook `Stop`), un par un, en FIFO — jamais au milieu d'une phase.

Chaque projet garde sa propre file (`<projet>/.claude/queue/`) ; un **index global**
(`~/.claude/promptq/projects.json`) recense les projets connus pour qu'une **seule interface**
gère les sessions de **tous** les projets.

## Contenu

```
promptq.py          CLI + serveur web (stdlib only, aucune dépendance)
promptq-ui.html     interface web (arborescence projets · sessions · file/historique)
hooks/              hooks à brancher dans un projet (auto-localisés)
  queue-register.py    UserPromptSubmit — enregistre la session + commandes « pq: … »
  queue-flush.py       Stop            — dépile et réinjecte le prochain prompt
  session-name-prompt.py SessionStart  — propose de nommer la session
```

## Utilisation

```bash
# interface web (toutes sessions, tous projets)
python3 ~/PromptQ/promptq.py serve            # http://127.0.0.1:8777

# en ligne de commande
python3 ~/PromptQ/promptq.py add "Refais les vignettes" -s <label|id>
python3 ~/PromptQ/promptq.py list
python3 ~/PromptQ/promptq.py reorder 3 1 2
python3 ~/PromptQ/promptq.py sessions
python3 ~/PromptQ/promptq.py projects [list|add|rm]
```

Depuis le chat d'une session : `pq: label <nom>` pour la nommer, `pq: whoami` pour voir son id.

## Brancher promptq sur un projet

Ajoute ces trois hooks au `.claude/settings.json` du projet (chemins absolus vers ce dépôt) :

```json
{
  "hooks": {
    "UserPromptSubmit": [{ "hooks": [{ "type": "command",
      "command": "python3 \"$HOME/PromptQ/hooks/queue-register.py\"" }] }],
    "Stop":             [{ "hooks": [{ "type": "command",
      "command": "python3 \"$HOME/PromptQ/hooks/queue-flush.py\"" }] }],
    "SessionStart":     [{ "hooks": [{ "type": "command",
      "command": "python3 \"$HOME/PromptQ/hooks/session-name-prompt.py\"" }] }]
  }
}
```

Le projet s'inscrit **tout seul** dans l'index global dès qu'une de ses sessions soumet un prompt
(ou via `promptq.py projects add` dans le dossier du projet). Les hooks localisent `promptq.py`
relativement à eux-mêmes — aucune configuration de chemin nécessaire.

## Stockage

| Quoi | Où |
|---|---|
| Index global des projets | `~/.claude/promptq/projects.json` (override `$PROMPTQ_HOME`) |
| File d'un projet | `<projet>/.claude/queue/sessions.json` + `q-<session>/*.txt` |
| Historique d'une session | lu dans le transcript Claude Code (`~/.claude/projects/<cwd>/<session>.jsonl`) |
