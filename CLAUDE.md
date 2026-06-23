# CLAUDE.md — Conventions de travail sur promptq

Guide pour tout assistant (et tout contributeur) travaillant sur **promptq**.

## Ce qu'est promptq (et ce qu'il n'est pas)

promptq est un outil **autonome et générique** : une **file d'attente de prompts par session
Claude Code**, utilisable depuis un terminal ou une **interface web locale**. On empile des prompts
pendant qu'une session travaille ; ils ne sont injectés que lorsque l'agent a **réellement terminé**
sa tâche en cours (hook `Stop`), un par un, en FIFO — jamais au milieu d'une phase.

Il est **cross-projet** : chaque projet garde sa propre file, et une seule UI gère les sessions de
tous les projets.

> promptq n'est lié à **aucun** projet applicatif. Pas de logique métier, pas de jeu, pas de 3D —
> uniquement de la tuyauterie autour des sessions Claude Code. (Il a été extrait du dépôt MythFight,
> mais n'a plus rien à voir avec lui.)

## Stack & contraintes (à préserver)

- **Python 3, bibliothèque standard uniquement.** Aucune dépendance externe, aucun `pip install`.
- **Aucune étape de build.** `promptq.py` se lance directement.
- **UI = un seul fichier HTML** (`promptq-ui.html`) en **vanilla JS/CSS**, sans framework ni CDN —
  doit fonctionner **hors-ligne**. Pas de dépendance réseau.
- Cible : Python ≥ 3.9 (utilise `datetime.fromisoformat`, `http.server`, `glob`…).

Garder ces contraintes : la valeur de l'outil tient à sa simplicité « zéro install, un fichier ».

## Architecture

| Pièce | Rôle |
|---|---|
| `promptq.py` | CLI **et** serveur web (`serve`). Toute la logique vit ici. |
| `promptq-ui.html` | Interface web servie par `serve` (lue sur disque à chaque requête). |
| `hooks/queue-register.py` | Hook `UserPromptSubmit` : enregistre la session + commandes `pq: …`. |
| `hooks/queue-flush.py` | Hook `Stop` : dépile le prochain prompt et le réinjecte. |
| `hooks/session-name-prompt.py` | Hook `SessionStart` : propose de nommer la session. |

Les hooks **localisent `promptq.py` relativement à eux-mêmes** (`__file__`) — aucun chemin en dur.

### Stockage

| Donnée | Emplacement |
|---|---|
| Index global des projets connus | `~/.claude/promptq/projects.json` (override `$PROMPTQ_HOME`) |
| File d'un projet | `<projet>/.claude/queue/sessions.json` + `q-<session>/*.txt` |
| Historique d'une session | **lu** dans le transcript Claude Code (`~/.claude/projects/<cwd-échappé>/<session>.jsonl`) |

La file est **FIFO par nom de fichier** (`<time_ns>-<pid>.txt`). Le réordonnancement renomme les
fichiers de façon à trier dans l'ordre voulu tout en restant **antérieurs aux futurs ajouts**.

L'historique n'est **pas** stocké par promptq : il est reconstruit depuis le transcript, en filtrant
les messages `type:"user"` dont `promptSource ∈ {typed, queued}` (tapés + soumis via la file),
excluant résultats d'outils, injections du harness et caveats.

## Invariants à ne pas casser

1. **FIFO + flush uniquement sur `Stop`.** Un prompt en file ne doit jamais s'insérer au milieu d'une
   tâche ; il n'est dépilé que lorsque l'agent a fini (`queue-flush.py`).
2. **Un hook ne casse jamais la session.** Toute la logique des hooks est sous `try/except` → en cas
   de pépin, on laisse la session continuer/s'arrêter normalement (jamais de crash, jamais de blocage
   inconditionnel).
3. **Le serveur ne touche que des projets connus.** Toute requête mutante valide sa racine de projet
   contre l'index global (`_project()`), sauf `POST /api/project-add` (point d'entrée d'inscription,
   qui valide que le dossier existe). Ne jamais écrire dans un chemin arbitraire fourni par le client.
4. **Les éléments de file sont référencés par id stable** (nom de fichier), pas par index — robuste
   quand le hook `Stop` dépile en concurrence de l'UI.
5. **Identité git = compte perso** (`Sulliwen`). L'identité globale de la machine est un compte de
   travail : poser l'identité **localement** dans ce dépôt, ne jamais mélanger.

## Langue

- **Textes destinés à l'utilisateur (UI, messages CLI, prompts des hooks) : français.**
- **Identifiants : anglais.** Commentaires et docstrings : français (cohérent avec l'existant).

## Lancer & tester (pas de suite de tests automatisée)

```bash
python3 promptq.py serve            # UI sur http://127.0.0.1:8777
python3 promptq.py --help           # sous-commandes : add/list/rm/clear/sessions/reorder/projects/label/serve
```

Avant de valider un changement :

- **Python** : `python3 -c "import ast; ast.parse(open('promptq.py').read())"`.
- **JS de l'UI** : extraire le bloc `<script>` de `promptq-ui.html` et `node --check` dessus
  (les globals navigateur sont sans incidence pour la seule vérif de syntaxe).
- **Vérif visuelle** : `promptq-ui.html` est servie depuis le disque (un rafraîchissement suffit, pas
  de redémarrage). Une capture headless est utile :
  `google-chrome --headless=new --screenshot=/tmp/x.png --virtual-time-budget=4000 http://127.0.0.1:8777/`.
- Tester les mutations sur une **session jetable** (id fictif jamais flushé), pas sur une vraie session
  active — sinon les prompts ajoutés seront réellement injectés.

## API du serveur (référence)

`GET /api/sessions` · `GET /api/queue?session=&project=` · `GET /api/history?session=&project=`
· `GET /api/browse?path=` (explorateur de dossiers de l'UI, lecture seule)
`POST` `/api/add` · `/api/rm` · `/api/edit` · `/api/clear` · `/api/reorder` · `/api/label`
· `/api/session-delete` · `/api/project-add` · `/api/session-new` (corps JSON `{session, project, …}`).

`/api/session-new` lance une **vraie session Claude interactive** : `launch_session()` génère un
`--session-id`, pré-inscrit la session, écrit un script de lancement et ouvre un terminal
(`wt.exe`/WSLg/…, override `$PROMPTQ_TERMINAL` avec gabarit `{script}`). C'est le seul endroit où le
serveur **lance un processus** — à garder local et limité aux projets connus.
