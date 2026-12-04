# NodeHop — contexte du projet pour les agents IA

## En une phrase
NodeHop passe le relais du travail en cours (d'abord des sessions Claude Code) d'une machine à l'autre : quand le capot du MacBook se ferme, l'agent est arrêté, copié sur le Mac mini et repris là-bas avec la même conversation. Quand le MacBook revient, le travail lui est rendu.

## Pourquoi
L'auteur travaille avec des agents Claude Code (abonnement, modèle dans le cloud) sur un MacBook Pro M5 Pro. Pendant un hackathon, en fermant le MacBook pour rentrer, tout s'est arrêté. Il veut garder la puissance du MacBook quand il l'utilise, et que le Mac mini (toujours allumé à la maison) prenne le relais automatiquement sinon, puis rende la main. Image retenue : une course de relais entre un cheval rapide (MacBook) et un plus lent (Mac mini), qui reprend là où l'autre s'est arrêté sans tout refaire.

Projet open source (licence MIT), dépôt privé pour l'instant : `BuildRunnerFr/NodeHop`. Nom choisi après vérification (Handoff, LidOff, HopNest, Swifter étaient pris ou ambigus).

## Décisions prises
- **Passage de relais, pas migration à chaud.** On n'essaie pas de déplacer un processus vivant : on arrête, on copie l'état, on relance de l'autre côté.
- **Python 3.9+, bibliothèque standard uniquement.** Aucune dépendance. Outils système requis : `ssh`, `rsync`, `tmux`, `claude`.
- **Un seul outil installé sur chaque machine**, avec sa propre config. Une machine est `primary` (le MacBook) ; les autres reçoivent le travail.
- **Agents lancés dans tmux** (session `nh-<projet>`) pour pouvoir les arrêter proprement (Ctrl-C ×2 puis kill) et s'y rattacher depuis n'importe où.
- **Transport : SSH + rsync** (Tailscale recommandé). SSH **sans mot de passe** obligatoire (clé ou Tailscale SSH) : NodeHop ne gère jamais de mot de passe.
- **Même chemin absolu des projets sur toutes les machines** (Claude Code lie les sessions au chemin). Pas de remappage de chemins pour l'instant.
- **Architecture en modules** : un cœur commun (machines, propriétaire de chaque projet, transfert) + un module par type de tâche. Seul `claude-code` existe.
- **Pré-synchronisation toutes les 5 min** depuis le primary, car macOS laisse peu de temps au script de mise en veille.
- **Retour automatique** : la machine secondaire lance `nodehop watch`, sonde l'origine et lui rend le travail après `confirm_polls` réponses consécutives (anti-rebond).

## Flux
```
capot fermé → SleepWatcher → nodehop on-sleep (sur le primary)
  pour chaque projet possédé ici :
    1. module.stop()       arrête l'agent dans tmux
    2. module.snapshot()   trouve la session Claude (id + dossier)
    3. rsync projet (--delete, excludes) + dossier de session Claude
    4. ssh cible "nodehop receive <projet> --from <moi> --meta <json>"
         → la cible note qu'elle est propriétaire et relance
           `claude --resume <id> "<resume_prompt>"` dans tmux (si l'agent tournait)
    5. état local : owner = cible, origin = moi
  en cas d'échec : on garde la propriété, et on relance en local (sauf veille)

Mac mini : nodehop watch (launchd, KeepAlive)
  toutes les poll_seconds : l'origine répond à `nodehop ping` ?
  après confirm_polls succès d'affilée → handoff inverse vers l'origine
```

## Carte du code
| Fichier | Rôle |
| --- | --- |
| `nodehop/cli.py` | argparse ; toutes les commandes (`init`, `peer`, `project`, `status`, `start`, `attach`, `stop`, `handoff`, `pull`, `sync`, `watch`, `on-sleep`, `on-wake`, `install-hooks`, `ping`, `receive` caché) ; option `-n/--dry-run` |
| `nodehop/config.py` | dataclasses `Config`, `Peer`, `Project` ; JSON dans `~/.config/nodehop/config.json` (`NODEHOP_HOME` le remplace, utilisé par les tests) |
| `nodehop/state.py` | `state.json` : propriétaire / origine / session par projet ; verrou `fcntl` pour éviter deux relais simultanés |
| `nodehop/runner.py` | wrapper `subprocess` : journal, dry-run, `sleep` injectable ; `CommandError` |
| `nodehop/transport.py` | `SSHTransport` : `remote()`, `nodehop()`, `is_up()`, `push_dir()` (rsync). Préfixe un PATH Homebrew car les shells SSH non interactifs ne l'ont pas |
| `nodehop/core.py` | classe `NodeHop` : `handoff`, `receive`, `pull`, `sync`, `on_sleep`, `on_wake`, `watch_tick`/`watch`, `status` |
| `nodehop/modules/base.py` | classe `Module` + cycle de vie tmux partagé |
| `nodehop/modules/claude_code.py` | trouve `~/.claude/projects/<chemin encodé>/<id>.jsonl` (chemin encodé = tout caractère non alphanumérique → `-`), avec repli en lisant le champ `cwd` des fichiers de session ; construit la commande `claude --resume` |
| `nodehop/hooks.py` | macOS : bloc balisé dans `~/.sleep` / `~/.wakeup` (SleepWatcher), LaunchAgents `dev.nodehop.sync` (primary) et `dev.nodehop.watch` (autres) |
| `tests/test_nodehop.py` | 16 tests unittest avec un `FakeRunner` (simule tmux, ssh, rsync) : aucun réseau requis |

Lancer les tests : `python3 -m unittest discover -s tests -v`

## Config utile (`config.json`)
`excludes` (node_modules, .venv…), `claude_args` (ex. `["--permission-mode", "acceptEdits"]` pour qu'un agent repris sans personne ne bloque pas sur une permission), `resume_prompt`, `poll_seconds` (30), `confirm_polls` (2), `extra_path`, `claude_bin`.

## Matériel et réseau de l'auteur
- MacBook Pro (M5 Pro) = primary ; Mac mini à la maison = secondaire.
- Accès SSH au Mac mini : utilisateur `totoro`, hôte `mac-mini-de-totoro`. Ne jamais stocker ni demander de mot de passe : configurer une clé (`ssh-copy-id`) ou Tailscale SSH.
- Le retour (`watch`, `pull`) exige aussi que le Mac mini puisse se connecter en SSH au MacBook.

## État actuel (v0.1)
- Code écrit et tests unitaires verts, **jamais exécuté sur de vrais Mac** (développé dans un conteneur Linux sans SSH).
- Prochaine étape : test manuel sur un projet jetable (`~/code/nodehop-test`) : `nodehop -n handoff`, puis vrai `handoff`, `attach` sur le Mac mini, puis `pull`. Les hooks du capot seulement quand le manuel marche. Les étapes détaillées sont dans le README.

## Points à vérifier en priorité sur macOS
1. Le `rsync` de macOS récents est `openrsync` : vérifier `-az --delete --exclude -e`. Les chemins avec espaces ne sont pas protégés côté distant.
2. SleepWatcher : combien de temps macOS attend `~/.sleep`, et le Wi-Fi est-il encore actif ? Sinon, s'appuyer sur la pré-synchro et un handoff manuel.
3. `claude --resume <id> "<prompt>"` ouvre bien une session interactive qui continue ; le format de `~/.claude/projects` n'est pas une API publique et peut changer.
4. Arrêt dans tmux : deux Ctrl-C suffisent-ils pour quitter Claude Code proprement avant le `kill-session` ?
5. Une connexion SSH non interactive trouve-t-elle `nodehop`, `tmux` et `claude` (installés via pipx/Homebrew/`~/.local/bin`) ?

## Défauts connus
- En dry-run, le journal affiche encore « now running on <cible> » (cosmétique ; l'état n'est pas modifié).
- `pull` bloque jusqu'à la fin du handoff distant.
- Pas de remappage de chemins si les noms d'utilisateur diffèrent entre machines.
- macOS uniquement pour les hooks (le cœur est portable).

## Feuille de route
1. Valider le relais Claude Code sur les deux Mac et corriger ce qui casse.
2. Module PyTorch : checkpoints fréquents (poids, optimiseur, étape, position dans les données), checkpoint forcé avant la veille, reprise sur l'autre machine. Si la mémoire est plus petite : batch réduit + accumulation de gradients.
3. Module « commande générique ».
4. Remappage de chemins, Linux, plus de deux machines.
5. Passer le dépôt en public, publier sur PyPI / Homebrew (vérifier que le nom `nodehop` est libre).

## Conventions
- Rester sans dépendance externe et compatible Python 3.9 (pas de `match`, pas de `X | Y` hors annotations).
- Toute commande système passe par `Runner.run` (dry-run et tests en dépendent) ; mettre `mutating=False` pour une simple vérification.
- Toute écriture d'état passe par `NodeHop._record` (respecte le dry-run).
- Un nouveau type de tâche = une sous-classe de `Module` enregistrée dans `nodehop/modules/__init__.py`, avec des tests à base de `FakeRunner`.
- README en anglais (projet open source) ; l'auteur échange en français.
