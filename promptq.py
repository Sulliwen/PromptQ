#!/usr/bin/env python3
"""promptq — file d'attente de prompts par session Claude Code.

Permet d'ajouter des prompts dans une file d'attente *depuis un terminal séparé*,
pendant que l'agent principal travaille. Les prompts ne sont injectés QUE lorsque
l'agent a réellement terminé sa dernière tâche (hook `Stop`), un par un, en FIFO —
jamais inséré au milieu d'une phase planifiée par l'agent.

L'outil est GÉNÉRIQUE et CROSS-PROJET : il n'a rien de spécifique à un dépôt. Chaque
projet garde sa propre file (`<projet>/.claude/queue/`), mais un index global
(`~/.claude/promptq/projects.json`) recense les projets connus pour qu'UNE seule UI
(`serve`) gère les sessions de TOUS les projets. Tout projet qui adopte ce `promptq.py`
+ ses hooks s'inscrit tout seul dans l'index dès qu'une session y soumet un prompt.

Pièces :
  - ce CLI (add / list / rm / clear / sessions / reorder / projects)  ← lancé par l'utilisateur
  - une UI web locale (`serve`, page `promptq-ui.html`)               ← gestion, tous projets
  - .claude/hooks/queue-register.py (UserPromptSubmit)                ← enregistre les sessions
  - .claude/hooks/queue-flush.py    (Stop)                            ← dépile et réinjecte

Stockage :
  ~/.claude/promptq/projects.json          index GLOBAL des racines de projet connues
                                           (override : $PROMPTQ_HOME)
  <projet>/.claude/queue/sessions.json     registre session_id -> {cwd, last_seen, …}
  <projet>/.claude/queue/q-<session>/      un .txt par prompt en attente (nom = tri FIFO)

Usage :
  tools/promptq.py add "Refais les vignettes du menu de construction"
  echo "prompt multi-ligne…" | tools/promptq.py add
  tools/promptq.py list
  tools/promptq.py rm 2
  tools/promptq.py clear
  tools/promptq.py sessions
  tools/promptq.py reorder 3 1 2          # nouvel ordre de la file (perm. des indices)
  tools/promptq.py projects               # liste les projets suivis (add/rm pour gérer l'index)
  tools/promptq.py serve                  # UI web cross-projet (http://127.0.0.1:8777)
  # cibler une session précise (id complet ou préfixe non ambigu) :
  tools/promptq.py add -s 3f2a "…"
"""
import os
import sys
import json
import time
import glob
import argparse


# --------------------------------------------------------------------------- #
# Emplacements
# --------------------------------------------------------------------------- #
def project_dir():
    """Racine du projet courant, par ordre de priorité :
    1. $CLAUDE_PROJECT_DIR — posé par Claude Code quand un hook tourne (autoritaire).
    2. Copie installée `<projet>/.claude/promptq.py` : la racine est le parent de
       `.claude/` (cas « installé », sans dépendre de l'env).
    3. Sinon (dépôt source, où promptq.py est à la racine, ou appel CLI générique) :
       le répertoire courant — signal naturel quand un humain/agent lance la commande.
    """
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return os.path.realpath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(here) == ".claude":
        return os.path.realpath(os.path.join(here, ".."))
    return os.path.realpath(os.getcwd())


def queue_root(root=None):
    return os.path.join(root or project_dir(), ".claude", "queue")


def sessions_file(root=None):
    return os.path.join(queue_root(root), "sessions.json")


# --------------------------------------------------------------------------- #
# Registre GLOBAL des projets (cross-projet)
# --------------------------------------------------------------------------- #
# La file d'attente vit dans chaque projet (`<projet>/.claude/queue/`). Pour qu'une
# seule UI puisse gérer LES sessions de TOUS les projets, on tient un index global
# des racines de projet connues. Il est alimenté automatiquement dès qu'un hook
# `register()`/`set_label()` tourne dans un projet — donc tout projet qui adopte ce
# `promptq.py` + ses hooks s'y inscrit tout seul.
def global_root():
    env = os.environ.get("PROMPTQ_HOME")
    if env:
        return os.path.realpath(env)
    return os.path.join(os.path.expanduser("~"), ".claude", "promptq")


def projects_index_file():
    return os.path.join(global_root(), "projects.json")


def load_projects():
    try:
        with open(projects_index_file()) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_projects(d):
    os.makedirs(global_root(), exist_ok=True)
    tmp = projects_index_file() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, projects_index_file())


def touch_project(root):
    """Inscrit (ou rafraîchit) une racine de projet dans l'index global."""
    root = os.path.realpath(root)
    d = load_projects()
    rec = d.get(root, {})
    rec["last_seen"] = time.time()
    d[root] = rec
    save_projects(d)


def forget_project(root):
    root = os.path.realpath(root)
    d = load_projects()
    if root in d:
        del d[root]
        save_projects(d)
        return True
    return False


# --------------------------------------------------------------------------- #
# Installation des hooks promptq dans un projet
# --------------------------------------------------------------------------- #
# Dossier source des hooks canoniques, livrés à côté de ce `promptq.py`.
HOOKS_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks")

# (événement Claude Code, script du hook, champs supplémentaires de l'entrée).
HOOK_SPECS = [
    ("UserPromptSubmit", "queue-register.py", {}),
    ("Stop", "queue-flush.py", {}),
    ("SessionStart", "session-name-prompt.py",
     {"statusMessage": "Nommage de session (file promptq)"}),
]


def _hook_already_declared(entries, script):
    """Vrai si un hook référençant `script` (quel que soit son chemin) est déjà
    déclaré — évite les doublons même si le projet pointe vers un autre dossier."""
    for entry in entries or []:
        for h in entry.get("hooks", []):
            if script in (h.get("command") or ""):
                return True
    return False


def install_project_hooks(root):
    """Installe les hooks promptq dans un projet, de façon idempotente.

    Copie les scripts canoniques dans `<root>/.claude/hooks/` (rafraîchis à
    chaque fois) et les déclare dans `<root>/.claude/settings.json` SANS écraser
    la config existante ni dupliquer un hook déjà présent. Renvoie la liste des
    événements nouvellement déclarés (vide si tout était déjà en place)."""
    import shutil as _shutil
    root = os.path.realpath(root)
    dest_hooks = os.path.join(root, ".claude", "hooks")
    os.makedirs(dest_hooks, exist_ok=True)

    for _evt, script, _extra in HOOK_SPECS:
        src = os.path.join(HOOKS_SRC, script)
        if os.path.isfile(src):
            dst = os.path.join(dest_hooks, script)
            _shutil.copy2(src, dst)
            os.chmod(dst, 0o755)

    # Les hooks localisent `promptq` relativement à eux-mêmes (dossier parent du
    # dossier hooks/). Hors du repo source, ce module n'existe pas → on dépose une
    # copie de `promptq.py` dans `<root>/.claude/` pour qu'`import promptq` ET le
    # `project_dir()` (fallback = parent du dossier `.claude/`) résolvent au bon
    # projet, sans dépendre de CLAUDE_PROJECT_DIR. Inutile (et indésirable) dans le repo
    # source, qui a déjà son propre promptq.py à la racine.
    src_self = os.path.abspath(__file__)
    if os.path.dirname(src_self) != root:
        _shutil.copy2(src_self, os.path.join(root, ".claude", "promptq.py"))

    settings_path = os.path.join(root, ".claude", "settings.json")
    try:
        with open(settings_path) as f:
            settings = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        settings = {}
    hooks = settings.setdefault("hooks", {})

    added = []
    for evt, script, extra in HOOK_SPECS:
        entries = hooks.setdefault(evt, [])
        if _hook_already_declared(entries, script):
            continue
        cmd = {"type": "command",
               "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/%s"' % script,
               "timeout": 10}
        cmd.update(extra)
        entries.append({"hooks": [cmd]})
        added.append(evt)

    if added:
        tmp = settings_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, settings_path)
    return added


def known_project_roots():
    """Projets connus de l'index global qui ont effectivement une file."""
    return [r for r in load_projects() if os.path.isfile(sessions_file(r))]


def indexed_project_roots():
    """Tous les projets inscrits à l'index global, file ou pas.

    Sur-ensemble de known_project_roots() : inclut les projets fraîchement
    ajoutés qui n'ont pas encore de session (donc pas de sessions.json).
    """
    return list(load_projects())


def project_name(root):
    return os.path.basename(os.path.normpath(root)) or root


# Une session est « active » si elle a soumis un prompt dans cette fenêtre.
ACTIVE_WINDOW_S = 8 * 3600
# Au-delà, on purge l'entrée du registre (session jugée close).
PRUNE_S = 7 * 86400


def session_dir(session_id, root=None):
    return os.path.join(queue_root(root), "q-" + session_id)


# --------------------------------------------------------------------------- #
# Registre des sessions (par projet)
# --------------------------------------------------------------------------- #
def load_sessions(root=None):
    try:
        with open(sessions_file(root)) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_sessions(d, root=None):
    # Purge les sessions trop vieilles (closes) ET leur file résiduelle.
    now = time.time()
    for sid in [s for s, r in d.items() if now - r.get("last_seen", 0) > PRUNE_S]:
        for path in list_files(sid, root):
            try:
                os.remove(path)
            except OSError:
                pass
        try:
            os.rmdir(session_dir(sid, root))
        except OSError:
            pass
        del d[sid]
    os.makedirs(queue_root(root), exist_ok=True)
    tmp = sessions_file(root) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, sessions_file(root))


def register(session_id, cwd, prompt):
    """Appelé par le hook UserPromptSubmit : marque la session comme active."""
    d = load_sessions()
    rec = d.get(session_id, {})
    rec["cwd"] = cwd or rec.get("cwd", "")
    rec["last_seen"] = time.time()
    if prompt:
        rec["last_prompt"] = prompt.strip().replace("\n", " ")[:120]
    rec.pop("waiting", None)  # un nouveau prompt = l'utilisateur a répondu → plus en attente
    rec.pop("idle", None)  # la session repart au travail → plus inactive
    d[session_id] = rec
    save_sessions(d)
    touch_project(project_dir())  # auto-inscription dans l'index global


def set_label(session_id, label, cwd=None):
    """Donne (ou retire si label vide) un nom lisible à une session."""
    d = load_sessions()
    rec = d.get(session_id, {})
    if cwd:
        rec.setdefault("cwd", cwd)
    rec["last_seen"] = time.time()
    if label:
        rec["label"] = label
    else:
        rec.pop("label", None)
    d[session_id] = rec
    save_sessions(d)
    touch_project(project_dir())  # auto-inscription dans l'index global


def set_waiting(session_id, message="", cwd=None):
    """Marque une session comme en attente d'une réponse utilisateur (hook Notification).

    Tant que la session attend (demande de permission, question interactive…), le hook
    Stop ne se déclenche pas → la file ne se dépile pas. Ce drapeau permet à l'UI d'alerter.
    """
    d = load_sessions()
    rec = d.get(session_id, {})
    if cwd:
        rec.setdefault("cwd", cwd)
    rec["last_seen"] = time.time()  # une session qui attend est bien vivante
    rec["waiting"] = {"since": time.time(), "message": (message or "").strip()[:200]}
    rec.pop("idle", None)  # attente d'une réponse ≠ inactivité : états mutuellement exclusifs
    d[session_id] = rec
    save_sessions(d)


def clear_waiting(session_id):
    """Retire le drapeau d'attente (la session a repris / l'utilisateur a répondu)."""
    d = load_sessions()
    rec = d.get(session_id)
    if rec and rec.pop("waiting", None) is not None:
        d[session_id] = rec
        save_sessions(d)


def set_idle(session_id, cwd=None):
    """Marque une session comme inactive : tour terminé (hook Stop) et file vide.

    Contrairement à `waiting` (bloquée sur une réponse), une session idle a fini son
    travail et n'a plus rien à dépiler — elle est donc disponible pour de nouveaux prompts.
    L'UI s'en sert pour signaler les sessions libres (badge + notif + titre d'onglet).
    """
    d = load_sessions()
    rec = d.get(session_id, {})
    if cwd:
        rec.setdefault("cwd", cwd)
    rec["last_seen"] = time.time()  # une session qui vient de finir est bien vivante (pas d'élagage)
    rec["idle"] = {"since": time.time()}
    rec.pop("waiting", None)  # une session qui s'arrête n'est plus en attente d'une réponse
    d[session_id] = rec
    save_sessions(d)


def clear_idle(session_id):
    """Retire le drapeau d'inactivité (la session a repris du travail)."""
    d = load_sessions()
    rec = d.get(session_id)
    if rec and rec.pop("idle", None) is not None:
        d[session_id] = rec
        save_sessions(d)


def delete_session(session_id, root=None):
    """Retire une session du registre du projet ET supprime sa file.

    N'agit que sur l'index/la file : ça ne ferme pas la session Claude Code
    elle-même, qui se ré-enregistrera si elle soumet un nouveau prompt.
    Renvoie True si la session existait dans le registre.
    """
    for path in list_files(session_id, root):
        try:
            os.remove(path)
        except OSError:
            pass
    try:
        os.rmdir(session_dir(session_id, root))
    except OSError:
        pass
    d = load_sessions(root)
    existed = session_id in d
    if existed:
        del d[session_id]
        save_sessions(d, root)
    return existed


# --------------------------------------------------------------------------- #
# File d'attente
# --------------------------------------------------------------------------- #
def enqueue(session_id, text, root=None):
    d = session_dir(session_id, root)
    os.makedirs(d, exist_ok=True)
    # Nom triable (FIFO) + pid pour l'unicité en cas d'ajouts rapprochés.
    name = f"{time.time_ns():020d}-{os.getpid()}.txt"
    path = os.path.join(d, name)
    with open(path, "w") as f:
        f.write(text)
    return path


def list_files(session_id, root=None):
    d = session_dir(session_id, root)
    if not os.path.isdir(d):
        return []
    return sorted(glob.glob(os.path.join(d, "*.txt")))


# --------------------------------------------------------------------------- #
# Historique : TOUS les prompts soumis à la session Claude Code.
# --------------------------------------------------------------------------- #
# Source de vérité = le transcript JSONL que Claude Code écrit pour chaque session
# (`~/.claude/projects/<cwd-échappé>/<session-id>.jsonl`). On y lit les prompts
# réellement soumis — y compris ceux tapés directement (hors promptq). On retrouve
# le fichier par glob sur l'id de session (pas de calcul d'échappement de chemin).
#
# `promptSource` qualifie chaque message user du transcript :
#   "typed"  → prompt tapé par l'utilisateur          ← on garde
#   "queued" → prompt soumis via promptq (file)        ← on garde
#   "system"/None → injections du harness, caveats…    ← on ignore
# (les résultats d'outils ont un contenu liste, pas de promptSource → ignorés)
_REAL_PROMPT_SOURCES = ("typed", "queued")


def transcript_path(session_id):
    hits = glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects",
                                  "*", session_id + ".jsonl"))
    return hits[0] if hits else None


def _msg_text(msg):
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b["text"] for b in c
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _epoch(ts):
    if not isinstance(ts, str):
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iter_transcript_prompts(session_id):
    """Génère (timestamp_iso, text) pour chaque vrai prompt soumis à la session."""
    path = transcript_path(session_id)
    if not path:
        return
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        # Pré-filtre bon marché : évite de parser les (gros) résultats d'outils.
        if "typed" not in line and "queued" not in line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") != "user" or e.get("promptSource") not in _REAL_PROMPT_SOURCES:
            continue
        text = _msg_text(e.get("message", {})).strip()
        if text:
            yield e.get("timestamp"), text


def history_items(session_id, root=None):
    """Tous les prompts soumis à la session, du plus récent au plus ancien."""
    out = []
    for i, (ts, text) in enumerate(_iter_transcript_prompts(session_id)):
        out.append({"id": str(i), "text": text, "ts": ts, "age": age(_epoch(ts))})
    out.reverse()
    return out


def history_count(session_id, root=None):
    return sum(1 for _ in _iter_transcript_prompts(session_id))


def pop(session_id, root=None):
    """Retire et renvoie le plus ancien prompt en attente (None si vide).

    L'historique n'est PLUS consigné ici : il est reconstruit depuis le transcript
    de la session (cf. `history_items`), qui couvre aussi les prompts hors promptq.
    """
    for path in list_files(session_id, root):
        try:
            with open(path) as f:
                text = f.read()
            os.remove(path)
            return text
        except FileNotFoundError:
            continue  # course avec une autre instance : tente le suivant
    return None


def queue_items(session_id, root=None):
    """File complète sous forme structurée : [{id, text}] dans l'ordre FIFO.

    `id` est le nom de fichier (identifiant stable) — robuste aux décalages
    d'index quand l'UI ajoute/retire/réordonne en concurrence du hook de flush.
    """
    items = []
    for path in list_files(session_id, root):
        try:
            with open(path) as f:
                text = f.read()
        except FileNotFoundError:
            continue
        items.append({"id": os.path.basename(path), "text": text})
    return items


def remove_item(session_id, basename, root=None):
    """Retire un prompt par son id (nom de fichier)."""
    os.remove(os.path.join(session_dir(session_id, root), os.path.basename(basename)))


def edit_item(session_id, basename, text, root=None):
    """Réécrit le contenu d'un prompt en place (l'ordre est préservé)."""
    path = os.path.join(session_dir(session_id, root), os.path.basename(basename))
    if not os.path.isfile(path):
        raise FileNotFoundError(basename)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def reorder(session_id, ordered_ids, root=None):
    """Réordonne la file selon `ordered_ids` (liste de noms de fichiers).

    Doit être une permutation EXACTE de la file actuelle. On renomme en deux
    temps (→ .tmp → nom final) pour éviter toute collision, avec des noms
    finaux qui (a) trient dans l'ordre voulu et (b) restent < aux futurs ajouts
    (ceux-ci utilisent `time_ns`, donc postérieurs à `base`).
    """
    d = session_dir(session_id, root)
    ordered_ids = [os.path.basename(x) for x in ordered_ids]
    current = [os.path.basename(p) for p in list_files(session_id, root)]
    if sorted(ordered_ids) != sorted(current):
        raise ValueError("l'ordre fourni n'est pas une permutation de la file actuelle")
    if not current:
        return
    base = time.time_ns()
    pid = os.getpid()
    staged = []
    for i, bn in enumerate(ordered_ids):
        tmp = os.path.join(d, f".reorder-{i}.tmp")
        os.rename(os.path.join(d, bn), tmp)
        staged.append((tmp, i))
    for tmp, i in staged:
        os.rename(tmp, os.path.join(d, f"{base + i:020d}-{pid}.txt"))


def sessions_payload(root=None):
    """Vue JSON-able des sessions d'UN projet, triée du plus récent au plus ancien."""
    d = load_sessions(root)
    rows = sorted(d.items(), key=lambda sr: sr[1].get("last_seen", 0), reverse=True)
    out = []
    for sid, rec in rows:
        ls = rec.get("last_seen", 0)
        out.append({
            "id": sid,
            "short": short(sid),
            "label": rec.get("label", ""),
            "last_prompt": rec.get("last_prompt", ""),
            "cwd": rec.get("cwd", ""),
            "age": age(ls),
            "last_seen": ls,
            "waiting": rec.get("waiting") or None,  # {since, message} si en attente d'une réponse
            "idle": rec.get("idle") or None,  # {since} si tour fini + file vide → session disponible
            "count": len(list_files(sid, root)),
            # history_count est volontairement absent : il se lit dans le transcript
            # (potentiellement gros) et serait trop coûteux à chaque /api/sessions.
            # L'UI charge l'historique (et son compte) à la demande, au dépliage.
        })
    return out


def global_sessions_payload():
    """Toutes les sessions de TOUS les projets connus, chacune taguée `project`.

    Triée du plus récent au plus ancien, tous projets confondus.
    """
    out = []
    for root in known_project_roots():
        for s in sessions_payload(root):
            s["project"] = root
            s["project_name"] = project_name(root)
            out.append(s)
    out.sort(key=lambda s: s.get("last_seen", 0), reverse=True)
    return out


def projects_payload():
    """Tous les projets connus de l'index, même ceux sans session.

    Permet à l'UI d'afficher un groupe (et son bouton « ＋ session ») dès
    l'inscription, avant qu'une session n'ait soumis le moindre prompt.
    """
    return [{"project": r, "project_name": project_name(r)}
            for r in indexed_project_roots()]


def browse_dir(path):
    """Liste les sous-dossiers d'un répertoire local (pour l'explorateur de l'UI).

    Lecture seule. `path` vide → dossier personnel (~). Les dossiers cachés (.) sont
    masqués ; chaque entrée indique si elle ressemble à un projet Claude (`.claude/`).
    """
    base = os.path.realpath(os.path.expanduser(path)) if path else os.path.expanduser("~")
    if not os.path.isdir(base):
        base = os.path.expanduser("~")
    dirs = []
    try:
        names = sorted(os.listdir(base), key=str.lower)
    except OSError:
        names = []
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(base, name)
        try:
            if os.path.isdir(full):
                dirs.append({"name": name, "path": full,
                             "claude": os.path.isdir(os.path.join(full, ".claude"))})
        except OSError:
            continue
    parent = os.path.dirname(base)
    return {"path": base, "parent": (parent if parent != base else None), "dirs": dirs}


def _open_browser(url):
    """Ouvre `url` dans le navigateur, en privilégiant Chrome côté Windows sous WSL.

    Sous WSL, `webbrowser.open` vise le navigateur Linux (souvent absent) ; on
    passe donc par `cmd.exe start chrome`, qui ouvre Chrome dans la session
    Windows. Repli silencieux sur `webbrowser` si cmd.exe est introuvable.
    Override possible via $PROMPTQ_BROWSER (gabarit contenant {url}).
    """
    import shlex as _shlex
    import shutil as _shutil
    import subprocess as _sp
    override = os.environ.get("PROMPTQ_BROWSER")
    if override:
        _sp.Popen(_shlex.split(override.replace("{url}", url)))
        return
    if _shutil.which("cmd.exe"):                       # WSL → Chrome côté Windows
        # `start` veut un titre vide en 1er argument quand l'URL est entre quotes.
        _sp.Popen(["cmd.exe", "/c", "start", "", "chrome", url],
                  stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
        return
    import webbrowser
    webbrowser.open(url)


# --------------------------------------------------------------------------- #
# Création d'une nouvelle session Claude Code (option A : terminal interactif)
# --------------------------------------------------------------------------- #
def _terminal_cmd(script):
    """Commande pour ouvrir un terminal qui exécute `script`.

    Override possible via $PROMPTQ_TERMINAL (gabarit contenant {script}).
    Détecte sinon, dans l'ordre : Windows Terminal (WSL), puis terminaux Linux.
    """
    import shlex as _shlex
    import shutil as _shutil
    override = os.environ.get("PROMPTQ_TERMINAL")
    if override:
        return _shlex.split(override.replace("{script}", script))
    if _shutil.which("wt.exe"):                       # WSL → Windows Terminal
        return ["wt.exe", "wsl.exe", "-e", "bash", script]
    if _shutil.which("x-terminal-emulator"):          # Linux (WSLg/X)
        return ["x-terminal-emulator", "-e", "bash", script]
    if _shutil.which("gnome-terminal"):
        return ["gnome-terminal", "--", "bash", script]
    if _shutil.which("konsole"):
        return ["konsole", "-e", "bash", script]
    if _shutil.which("xterm"):
        return ["xterm", "-e", "bash", script]
    raise ValueError("aucun terminal détecté (wt.exe / x-terminal-emulator / gnome-terminal / "
                     "konsole / xterm) — définis $PROMPTQ_TERMINAL (gabarit avec {script})")


def build_launch(root, label=""):
    """Prépare une nouvelle session : id, pré-inscription, script, commande terminal.

    Ne lance PAS le terminal (cf. launch_session) — sépare la logique testable du spawn.
    """
    import shlex as _shlex
    import shutil as _shutil
    import uuid as _uuid
    claude = _shutil.which("claude")
    if not claude:
        raise ValueError("binaire `claude` introuvable dans le PATH du serveur")
    sid = str(_uuid.uuid4())
    # Pré-inscription : la session apparaît tout de suite dans l'UI, déjà nommée
    # (le hook SessionStart ne redemandera donc pas son nom au lancement).
    d = load_sessions(root)
    rec = {"cwd": root, "last_seen": time.time()}
    if label:
        rec["label"] = label
    d[sid] = rec
    save_sessions(d, root)
    script = os.path.join(global_root(), "launchers", f"launch-{sid}.sh")
    try:
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w") as f:
            f.write("#!/bin/bash\n"
                    f"cd {_shlex.quote(root)} || exit 1\n"
                    f"exec {_shlex.quote(claude)} --session-id {sid}\n")
        os.chmod(script, 0o755)
        cmd = _terminal_cmd(script)
    except Exception:
        d = load_sessions(root)          # rollback de la pré-inscription
        d.pop(sid, None)
        save_sessions(d, root)
        try:
            os.remove(script)
        except OSError:
            pass
        raise
    return sid, cmd, script


def launch_session(root, label=""):
    """Crée et LANCE une nouvelle session Claude interactive dans un terminal."""
    import subprocess as _sp
    sid, cmd, _script = build_launch(root, label)
    _sp.Popen(cmd, cwd=root, stdin=_sp.DEVNULL, stdout=_sp.DEVNULL,
              stderr=_sp.DEVNULL, start_new_session=True)
    return sid, cmd


# --------------------------------------------------------------------------- #
# Résolution de session pour le CLI
# --------------------------------------------------------------------------- #
def _fmt_choices(pairs):
    """pairs = [(sid, rec)] → lignes lisibles pour aider à choisir avec -s."""
    lines = []
    for sid, rec in sorted(pairs, key=lambda sr: sr[1].get("last_seen", 0), reverse=True):
        tag = rec.get("label") or short(sid)
        lines.append(f"   -s {tag}  (vu il y a {age(rec.get('last_seen'))} — « {rec.get('last_prompt', '?')} »)")
    return "\n".join(lines)


def resolve_session(arg):
    d = load_sessions()
    if not d:
        return None, "Aucune session connue. Lance d'abord un prompt dans la session Claude Code cible."
    if arg:
        # 1) label exact (insensible à la casse)
        labelled = [s for s, r in d.items() if (r.get("label") or "").lower() == arg.lower()]
        if len(labelled) == 1:
            return labelled[0], None
        if len(labelled) > 1:
            return None, f"Plusieurs sessions portent le label « {arg} » :\n" + _fmt_choices(
                [(s, d[s]) for s in labelled]
            )
        # 2) id (exact ou préfixe)
        ids = [s for s in d if s == arg or s.startswith(arg)]
        if len(ids) == 1:
            return ids[0], None
        if not ids:
            return None, f"Aucune session ne correspond à « {arg} » (ni label ni id)."
        return None, "Préfixe d'id ambigu :\n" + _fmt_choices([(s, d[s]) for s in ids])
    # Défaut (pas de -s) : on ne devine que s'il n'y a AUCUNE ambiguïté.
    now = time.time()
    cwd = os.path.realpath(os.getcwd())
    active = [(s, r) for s, r in d.items() if now - r.get("last_seen", 0) <= ACTIVE_WINDOW_S]
    in_cwd = [(s, r) for s, r in active if os.path.realpath(r.get("cwd", "")) == cwd]
    pool = in_cwd or active or list(d.items())
    if len(pool) == 1:
        return pool[0][0], None
    return None, (
        "Plusieurs sessions actives — précise laquelle avec -s <label|id> :\n"
        + _fmt_choices(pool)
        + "\n   (astuce : dans la session voulue, tape « pq: label <nom> » pour la nommer une fois pour toutes)"
    )


def short(sid):
    return sid[:8]


def age(ts):
    if not ts:
        return "?"
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}min"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}j"


# --------------------------------------------------------------------------- #
# Commandes CLI
# --------------------------------------------------------------------------- #
def cmd_add(args):
    sid, err = resolve_session(args.session)
    if err:
        print("⛔ " + err, file=sys.stderr)
        return 1
    text = " ".join(args.text).strip() if args.text else sys.stdin.read().strip()
    if not text:
        print("⛔ Prompt vide (passe le texte en argument ou sur stdin).", file=sys.stderr)
        return 1
    enqueue(sid, text)
    n = len(list_files(sid))
    snippet = text.replace("\n", " ")
    if len(snippet) > 70:
        snippet = snippet[:67] + "…"
    print(f"✅ En file pour la session {short(sid)} (position {n}) : « {snippet} »")
    print("   Sera injecté quand l'agent aura terminé sa tâche en cours.")
    return 0


def cmd_list(args):
    sid, err = resolve_session(args.session)
    if err:
        print("⛔ " + err, file=sys.stderr)
        return 1
    files = list_files(sid)
    if not files:
        print(f"(file vide pour la session {short(sid)})")
        return 0
    print(f"File d'attente — session {short(sid)} ({len(files)} en attente) :")
    for i, path in enumerate(files, 1):
        with open(path) as f:
            text = f.read()
        first = text.strip().splitlines()[0] if text.strip() else ""
        if len(first) > 80:
            first = first[:77] + "…"
        extra = "" if text.strip().count("\n") == 0 else f" (+{text.strip().count(chr(10))} lignes)"
        print(f"  {i}. {first}{extra}")
    return 0


def cmd_rm(args):
    sid, err = resolve_session(args.session)
    if err:
        print("⛔ " + err, file=sys.stderr)
        return 1
    files = list_files(sid)
    if not (1 <= args.index <= len(files)):
        print(f"⛔ Index hors limites (1..{len(files)}).", file=sys.stderr)
        return 1
    os.remove(files[args.index - 1])
    print(f"🗑️  Retiré l'élément {args.index} de la session {short(sid)}.")
    return 0


def cmd_clear(args):
    sid, err = resolve_session(args.session)
    if err:
        print("⛔ " + err, file=sys.stderr)
        return 1
    files = list_files(sid)
    for path in files:
        os.remove(path)
    print(f"🗑️  File vidée pour la session {short(sid)} ({len(files)} retiré).")
    return 0


def cmd_sessions(args):
    d = load_sessions()
    if not d:
        print("Aucune session connue.")
        return 0
    default_sid, _ = resolve_session(None)
    rows = sorted(d.items(), key=lambda sr: sr[1].get("last_seen", 0), reverse=True)
    print("Sessions Claude Code connues (★ = cible par défaut depuis ce dossier) :")
    for sid, rec in rows:
        mark = "★" if sid == default_sid else " "
        n = len(list_files(sid))
        qn = f"{n} en file" if n else "file vide"
        name = f"« {rec['label']} »  " if rec.get("label") else ""
        print(f" {mark} {name}{short(sid)}  vu il y a {age(rec.get('last_seen'))}  [{qn}]")
        if rec.get("last_prompt"):
            print(f"      dernier prompt : « {rec['last_prompt']} »")
        print(f"      cwd : {rec.get('cwd', '?')}")
    return 0


def _looks_like_id(s):
    # id de session complet type UUID (l'agent le passe depuis le hook SessionStart) :
    # on autorise à labelliser même une session pas encore enregistrée.
    return bool(s) and "-" in s and len(s) >= 16


def cmd_label(args):
    sid, err = resolve_session(args.session)
    if err:
        if args.session and _looks_like_id(args.session):
            sid = args.session  # label par id complet : crée/maj l'entrée
        else:
            print("⛔ " + err, file=sys.stderr)
            return 1
    set_label(sid, args.name)
    if args.name:
        print(f"🏷️  Session {short(sid)} nommée « {args.name} ». Cible-la avec : -s {args.name}")
    else:
        print(f"🏷️  Label retiré de la session {short(sid)}.")
    return 0


def cmd_reorder(args):
    sid, err = resolve_session(args.session)
    if err:
        print("⛔ " + err, file=sys.stderr)
        return 1
    n = len(list_files(sid))
    if sorted(args.order) != list(range(1, n + 1)):
        print(f"⛔ Fournis une permutation des indices 1..{n} (ex. reorder 3 1 2).", file=sys.stderr)
        return 1
    current = [os.path.basename(p) for p in list_files(sid)]
    reorder(sid, [current[i - 1] for i in args.order])
    print(f"🔀 File réordonnée pour la session {short(sid)}.")
    return cmd_list(args)


def cmd_projects(args):
    """Liste / inscrit / retire les projets suivis par l'index global cross-projet."""
    if args.action == "add":
        root = os.path.realpath(os.path.expanduser(args.path or os.getcwd()))
        if not os.path.isdir(root):
            print(f"⛔ Dossier introuvable : {root}", file=sys.stderr)
            return 1
        touch_project(root)
        has_q = os.path.isfile(sessions_file(root))
        print(f"➕ Projet inscrit : {root}" + ("" if has_q else "  (pas encore de file — sera visible dès qu'une session y soumet un prompt)"))
        return 0
    if args.action == "rm":
        root = os.path.realpath(os.path.expanduser(args.path or os.getcwd()))
        print(("➖ Projet retiré de l'index : " + root) if forget_project(root) else f"(projet absent de l'index : {root})")
        return 0
    # défaut : liste
    roots = list(load_projects())
    if not roots:
        print("Aucun projet inscrit dans l'index global (~/.claude/promptq/projects.json).")
        print("Astuce : lance `promptq.py projects add` dans un projet, ou laisse un hook l'inscrire.")
        return 0
    cur = os.path.realpath(project_dir())
    print("Projets suivis (• = projet courant ; ⚠ = plus de file) :")
    for root in sorted(roots):
        rp = os.path.realpath(root)
        live = os.path.isfile(sessions_file(rp))
        n_sess = len(load_sessions(rp)) if live else 0
        n_q = sum(len(list_files(s, rp)) for s in load_sessions(rp)) if live else 0
        mark = "•" if rp == cur else " "
        warn = "" if live else "  ⚠ pas de file"
        print(f" {mark} {project_name(rp)}  ({n_sess} session(s), {n_q} en file){warn}")
        print(f"      {rp}")
    return 0


# --------------------------------------------------------------------------- #
# Usage Claude (consommation de l'abonnement)
# --------------------------------------------------------------------------- #
# Claude Code expose la même donnée que sa commande `/usage` via un endpoint OAuth.
# On réutilise le jeton stocké par Claude Code (`~/.claude/.credentials.json`) pour
# l'interroger : pourcentage consommé sur la fenêtre 5 h, sur la semaine, par modèle,
# avec les dates de reset. Tout est best-effort — jamais bloquant si hors-ligne ou
# jeton expiré (l'UI affiche alors « indisponible »).
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_CACHE_TTL = 60  # s — évite de marteler l'API à chaque rafraîchissement de l'UI
_usage_cache = {"at": 0.0, "data": None}


def claude_credentials_file():
    return os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")


def claude_oauth_token():
    """Jeton d'accès OAuth posé par Claude Code, ou None si absent."""
    try:
        with open(claude_credentials_file()) as f:
            oauth = (json.load(f) or {}).get("claudeAiOauth") or {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return oauth.get("accessToken"), oauth.get("expiresAt"), oauth.get("subscriptionType")


def fetch_usage(force=False):
    """Renvoie la consommation de l'abonnement Claude.

    Forme : {"ok": True, "subscription": "max", "five_hour": {...}, "seven_day": {...},
             "limits": [...], "fetched_at": <epoch>} ou {"ok": False, "error": "…"}.
    Résultat mis en cache USAGE_CACHE_TTL secondes (l'UI rafraîchit souvent).
    """
    import urllib.request
    import urllib.error

    now = time.time()
    if not force and _usage_cache["data"] and now - _usage_cache["at"] < USAGE_CACHE_TTL:
        return _usage_cache["data"]

    creds = claude_oauth_token()
    if not creds or not creds[0]:
        return {"ok": False, "error": "Aucun jeton Claude trouvé (~/.claude/.credentials.json)."}
    token, expires_at, subscription = creds

    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "anthropic-beta": "oauth-2025-04-20",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            msg = "Jeton Claude expiré ou refusé — relance une session Claude Code pour le rafraîchir."
        else:
            msg = "API usage Claude : HTTP %s." % e.code
        return {"ok": False, "error": msg}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "error": "Impossible de joindre l'API Claude (hors-ligne ?)."}
    except (ValueError, json.JSONDecodeError):
        return {"ok": False, "error": "Réponse usage Claude illisible."}

    data = {
        "ok": True,
        "subscription": subscription,
        "five_hour": raw.get("five_hour"),
        "seven_day": raw.get("seven_day"),
        "seven_day_opus": raw.get("seven_day_opus"),
        "seven_day_sonnet": raw.get("seven_day_sonnet"),
        "limits": raw.get("limits") or [],
        "fetched_at": now,
    }
    _usage_cache.update(at=now, data=data)
    return data


def cmd_usage(args):
    """Affiche la consommation de l'abonnement Claude en CLI."""
    u = fetch_usage(force=True)
    if not u.get("ok"):
        print("Usage indisponible :", u.get("error", "erreur inconnue"))
        return 1
    if u.get("subscription"):
        print("Plan : %s" % u["subscription"])
    rows = [
        ("Session · 5 h", u.get("five_hour")),
        ("Semaine · tous modèles", u.get("seven_day")),
        ("Semaine · Opus", u.get("seven_day_opus")),
        ("Semaine · Sonnet", u.get("seven_day_sonnet")),
    ]
    for label, obj in rows:
        if not obj or obj.get("utilization") is None:
            continue
        pct = round(obj["utilization"])
        bar = "█" * (pct // 5) + "·" * (20 - pct // 5)
        reset = obj.get("resets_at")
        when = ""
        if reset:
            try:
                from datetime import datetime, timezone
                left = datetime.fromisoformat(reset) - datetime.now(timezone.utc)
                secs = int(left.total_seconds())
                if secs > 0:
                    h, m = divmod(secs // 60, 60)
                    d, h = divmod(h, 24)
                    when = "  ↻ dans " + (f"{d} j {h} h" if d else (f"{h} h {m} min" if h else f"{m} min"))
            except ValueError:
                pass
        print(f"  {label:<24} {pct:>3} %  [{bar}]{when}")
    return 0


def cmd_serve(args):
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    here = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(here, "promptq-ui.html")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass  # silencieux

        def _send(self, body, ctype, code=200):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", code)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _project(self, data_or_qs):
            """Résout + valide la racine de projet d'une requête.

            On n'accepte QUE des projets déjà connus de l'index global : le serveur
            ne doit jamais pouvoir écrire dans un chemin arbitraire fourni par le client.
            """
            raw = data_or_qs.get("project")
            if isinstance(raw, list):
                raw = raw[0] if raw else ""
            raw = raw or ""
            root = os.path.realpath(os.path.expanduser(raw)) if raw else ""
            if not root or root not in {os.path.realpath(r) for r in indexed_project_roots()}:
                raise ValueError("projet inconnu ou non précisé")
            return root

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path in ("/", "/index.html"):
                try:
                    with open(html_path, "rb") as f:
                        self._send(f.read(), "text/html; charset=utf-8")
                except FileNotFoundError:
                    self._json({"error": "promptq-ui.html introuvable"}, 500)
            elif u.path == "/api/sessions":
                self._json({"sessions": global_sessions_payload(),
                            "projects": projects_payload()})
            elif u.path in ("/api/queue", "/api/history"):
                qs = urllib.parse.parse_qs(u.query)
                sid = (qs.get("session") or [""])[0]
                try:
                    root = self._project(qs)
                except ValueError as e:
                    self._json({"error": str(e)}, 400)
                    return
                if not sid:
                    self._json({"error": "session manquante"}, 400)
                elif u.path == "/api/history":
                    self._json({"items": history_items(sid, root)})
                else:
                    self._json({"items": queue_items(sid, root)})
            elif u.path == "/api/usage":
                qs = urllib.parse.parse_qs(u.query)
                self._json(fetch_usage(force=bool(qs.get("force"))))
            elif u.path == "/api/browse":
                self._json(browse_dir((urllib.parse.parse_qs(u.query).get("path") or [""])[0]))
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            try:
                data = self._body()
            except Exception:
                self._json({"error": "JSON invalide"}, 400)
                return
            sid = data.get("session", "")
            try:
                # Inscription d'un projet : point d'entrée de l'index, donc traité AVANT
                # la validation _project() (le projet n'est pas encore connu).
                if path == "/api/project-add":
                    raw = (data.get("path") or "").strip()
                    if not raw:
                        self._json({"error": "chemin manquant"}, 400)
                        return
                    proot = os.path.realpath(os.path.expanduser(raw))
                    if not os.path.isdir(proot):
                        self._json({"error": f"dossier introuvable : {proot}"}, 400)
                        return
                    touch_project(proot)
                    try:
                        install_project_hooks(proot)  # auto-branche les hooks promptq
                        hooks_ok = True
                    except Exception:
                        hooks_ok = False
                    has_sessions = os.path.isfile(sessions_file(proot))
                    if has_sessions:
                        note = "Projet ajouté."
                    elif hooks_ok:
                        note = ("Projet ajouté — hooks installés. Lance une session Claude Code "
                                "dans ce projet (ou « ＋ session ») pour qu'elle apparaisse ici.")
                    else:
                        note = ("Projet ajouté — hooks NON installés (dossier hooks/ introuvable). "
                                "Utilise « ＋ session » pour y lancer une session Claude Code.")
                    self._json({"ok": True, "project": proot, "has_sessions": has_sessions,
                                "note": note, "sessions": global_sessions_payload(),
                                "projects": projects_payload()})
                    return

                if path == "/api/project-remove":
                    # Retire un projet de l'index global (les fichiers de file restent
                    # sur disque ; il réapparaît s'il resoumet un prompt).
                    proot = self._project(data)
                    forget_project(proot)
                    self._json({"ok": True, "project": proot,
                                "sessions": global_sessions_payload(),
                                "projects": projects_payload()})
                    return

                if path == "/api/session-new":
                    # Crée + lance une session Claude interactive dans le projet (connu).
                    sroot = self._project(data)
                    sid_new, cmd = launch_session(sroot, (data.get("label") or "").strip())
                    self._json({"ok": True, "session": sid_new, "cmd": " ".join(cmd),
                                "sessions": global_sessions_payload(),
                                "projects": projects_payload()})
                    return

                root = self._project(data)
                if not sid:
                    self._json({"error": "session manquante"}, 400)
                    return
                if path == "/api/add":
                    text = (data.get("text") or "").strip()
                    if not text:
                        self._json({"error": "texte manquant"}, 400)
                        return
                    enqueue(sid, text, root)
                    self._json({"ok": True, "items": queue_items(sid, root)})
                elif path == "/api/rm":
                    remove_item(sid, data["id"], root)
                    self._json({"ok": True, "items": queue_items(sid, root)})
                elif path == "/api/edit":
                    text = (data.get("text") or "").strip()
                    if not text:
                        self._json({"error": "texte vide"}, 400)
                        return
                    edit_item(sid, data["id"], text, root)
                    self._json({"ok": True, "items": queue_items(sid, root)})
                elif path == "/api/clear":
                    for p in list_files(sid, root):
                        os.remove(p)
                    self._json({"ok": True, "items": []})
                elif path == "/api/reorder":
                    reorder(sid, data.get("order") or [], root)
                    self._json({"ok": True, "items": queue_items(sid, root)})
                elif path == "/api/label":
                    d = load_sessions(root)
                    rec = d.get(sid, {})
                    rec["last_seen"] = time.time()
                    name = (data.get("name") or "").strip()
                    if name:
                        rec["label"] = name
                    else:
                        rec.pop("label", None)
                    d[sid] = rec
                    save_sessions(d, root)
                    self._json({"ok": True, "sessions": global_sessions_payload()})
                elif path == "/api/session-delete":
                    delete_session(sid, root)
                    self._json({"ok": True, "sessions": global_sessions_payload()})
                else:
                    self._json({"error": "not found"}, 404)
            except FileNotFoundError:
                self._json({"error": "élément introuvable (file modifiée entre-temps ?)"}, 404)
            except ValueError as e:
                self._json({"error": str(e)}, 400)

    touch_project(project_dir())  # bootstrap : le projet courant apparaît tout de suite
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    roots = known_project_roots()
    print(f"🌐 promptq UI : {url}   (Ctrl-C pour arrêter)", flush=True)
    summary = (f"   {len(roots)} projet(s) suivi(s) : " + ", ".join(project_name(r) for r in roots)) if roots else "   (aucun projet encore inscrit)"
    print(summary, flush=True)
    if not args.no_browser:
        try:
            _open_browser(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 promptq UI arrêtée.")
    return 0


def main():
    p = argparse.ArgumentParser(prog="promptq", description="File d'attente de prompts par session Claude Code.")
    # Parent partagé : -s accepté APRÈS la sous-commande (forme naturelle « add -s audio »).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-s", "--session", help="label ou id de session (préfixe ok) ; défaut = l'unique session active")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", parents=[common], help="ajoute un prompt en file (arg ou stdin)")
    a.add_argument("text", nargs="*", help="le prompt (sinon lu sur stdin)")
    a.set_defaults(func=cmd_add)

    sub.add_parser("list", parents=[common], help="liste les prompts en attente").set_defaults(func=cmd_list)

    r = sub.add_parser("rm", parents=[common], help="retire le Nième prompt (1-based)")
    r.add_argument("index", type=int)
    r.set_defaults(func=cmd_rm)

    sub.add_parser("clear", parents=[common], help="vide la file").set_defaults(func=cmd_clear)
    sub.add_parser("sessions", help="liste les sessions connues").set_defaults(func=cmd_sessions)

    ro = sub.add_parser("reorder", parents=[common], help="réordonne la file (permutation des indices 1..N)")
    ro.add_argument("order", type=int, nargs="+", help="nouvel ordre, ex. : reorder 3 1 2")
    ro.set_defaults(func=cmd_reorder)

    pj = sub.add_parser("projects", help="liste / inscrit / retire les projets suivis (cross-projet)")
    pj.add_argument("action", nargs="?", choices=["list", "add", "rm"], default="list",
                    help="list (défaut) · add [chemin] · rm [chemin] — chemin par défaut = projet courant")
    pj.add_argument("path", nargs="?", help="chemin du projet (défaut : dossier courant)")
    pj.set_defaults(func=cmd_projects)

    sv = sub.add_parser("serve", help="lance l'interface web de gestion de la file")
    sv.add_argument("--host", default="127.0.0.1", help="adresse d'écoute (défaut 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8777, help="port (défaut 8777)")
    sv.add_argument("--no-browser", action="store_true", help="ne pas ouvrir le navigateur automatiquement")
    sv.set_defaults(func=cmd_serve)

    lb = sub.add_parser("label", parents=[common], help="nomme une session (name vide = retire le label)")
    lb.add_argument("name", nargs="?", default="", help="le nom (ex. audio) ; vide pour retirer")
    lb.set_defaults(func=cmd_label)

    sub.add_parser("usage", help="affiche la consommation de l'abonnement Claude").set_defaults(func=cmd_usage)

    args = p.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
