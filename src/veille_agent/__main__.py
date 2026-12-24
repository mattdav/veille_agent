"""Point d'entrée principal de l'agent de veille technologique.

Orchestration complète du pipeline :
    collecte → déduplication → filtrage → extraction → analyse
    → deepdive → briefing → persistance → recap mensuel (optionnel)

Usage::

    python -m veille_agent                    # run hebdomadaire complet
    python -m veille_agent --dry-run          # collecte + filtre sans Claude
    python -m veille_agent --email a@b.com    # avec envoi Gmail
    python -m veille_agent --recap            # recap mensuel uniquement
    python -m veille_agent --quotidien        # veille du jour (WebDAV, Telegram)
    python -m veille_agent --export-semaine D # exporte les articles retenus en JSON
    python -m veille_agent --no-deepdive      # désactiver le deepdive
    python -m veille_agent --no-youtube       # désactiver YouTube
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from veille_agent.bin.analyst import ScoredItem, analyze_batch, run_deepdives
from veille_agent.bin.briefing import (
    generate_html_briefing,
    generate_markdown_briefing,
)
from veille_agent.bin.collector import (
    collect_arxiv,
    collect_github_trending,
    collect_rss,
    deduplicate,
    mark_seen,
)
from veille_agent.bin.export import exporter_semaine
from veille_agent.bin.filter import pre_filter
from veille_agent.bin.mailer import send_email
from veille_agent.bin.profile import UserProfile, load_profile
from veille_agent.bin.publisher import publish_briefing
from veille_agent.bin.quotidien import (
    enregistrer_entrees,
    generer,
    lire_webdav,
    publier_webdav,
)
from veille_agent.bin.reader import fetch_fulltext
from veille_agent.bin.recap import generate_monthly_recap, persist_scored_items
from veille_agent.bin.telegram import envoyer_veille
from veille_agent.bin.youtube import collect_youtube

load_dotenv()

ATTENTE_REESSAI_S = 30
_JETON_BOT = re.compile(r"(api\.telegram\.org/bot)[^/\s'\"]+")


def _get_package_dir(folder_name: str) -> Path:
    """Retourne le chemin absolu d'un sous-dossier du package.

    Utilise ``__file__`` pour résoudre le chemin, ce qui fonctionne
    dans tous les contextes : installation normale, conteneur Docker,
    volume monté, mode éditable. Si ``VEILLE_DATA_DIR``, ``VEILLE_LOG_DIR``
    ou ``VEILLE_CONFIG_DIR`` est définie, elle désigne le dossier (hors
    du paquet).

    Args:
        folder_name: Nom du sous-dossier (``config``, ``data``, ``log``).

    Returns:
        Chemin vers le dossier (créé s'il n'existe pas).
    """
    # __file__ = /app/src/veille_agent/__main__.py
    # parent   = /app/src/veille_agent/
    override = os.environ.get(f"VEILLE_{folder_name.upper()}_DIR")
    folder_path = Path(override) if override else Path(__file__).parent / folder_name
    folder_path.mkdir(parents=True, exist_ok=True)
    return folder_path


class _FormatterSansJeton(logging.Formatter):
    """Masque le jeton de bot Telegram dans la ligne écrite, trace comprise."""

    def format(self, record: logging.LogRecord) -> str:
        return _JETON_BOT.sub(r"\1***", super().format(record))


def _setup_logging(log_path: Path) -> None:
    """Configure le logger applicatif vers ``log/app.log`` et stdout.

    Le StreamHandler garantit que les erreurs critiques apparaissent
    dans ``docker logs`` même si le volume log n'est pas monté.
    Les deux sorties masquent les jetons de bot Telegram, et ``httpx`` /
    ``httpcore`` n'écrivent plus les adresses appelées (niveau WARNING).
    """
    log_path.mkdir(parents=True, exist_ok=True)
    log_file = log_path / "app.log"

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for bibliotheque in ("httpx", "httpcore"):
        logging.getLogger(bibliotheque).setLevel(logging.WARNING)

    # Fichier — toutes les entrées DEBUG+
    fh = logging.FileHandler(str(log_file))
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(_FormatterSansJeton("%(asctime)s - %(levelname)s - %(message)s"))
    root.addHandler(fh)

    # Console — WARNING+ visibles dans docker logs
    sh = logging.StreamHandler()
    sh.setLevel(logging.WARNING)
    sh.setFormatter(_FormatterSansJeton("%(levelname)s: %(message)s"))
    root.addHandler(sh)


def run(
    profile: UserProfile,
    db_path: str,
    output_dir: Path,
    email_to: str | None = None,
    publish_path: str | None = None,
    dry_run: bool = False,
    enable_youtube: bool = True,
    enable_deepdive: bool = True,
    export_semaine: Path | None = None,
) -> list[ScoredItem]:
    """Exécute le pipeline hebdomadaire complet.

    Args:
        profile: Profil utilisateur chargé depuis ``profile.yaml``.
        db_path: Chemin vers la base SQLite.
        output_dir: Dossier de sortie pour les briefings.
        email_to: Si fourni, envoie le briefing HTML à cette adresse.
        publish_path: Si fourni, copie le briefing markdown vers ce
            répertoire en plus de ``output_dir`` (ex : vault Obsidian).
        dry_run: Collecte et filtre sans appeler Claude ni écrire en base.
        enable_youtube: Active la collecte YouTube (nécessite YOUTUBE_API_KEY).
        enable_deepdive: Active les deepdives pour les articles score >= 9.
        export_semaine: Si fourni, écrit les articles retenus (note >=
            ``profile.threshold``) dans ``semaine-<AAAA>-W<WW>.json`` de ce dossier.

    Returns:
        Liste des :class:`~veille_agent.bin.analyst.ScoredItem` produits.
    """
    print("1/6 — Collecte des sources...")
    items = []
    items += collect_rss(profile.rss_feeds, since_days=profile.rss_since_days)
    items += collect_arxiv(profile.arxiv_categories)
    items += collect_github_trending(profile.github_topics)
    if enable_youtube and profile.youtube_channels:
        items += collect_youtube(
            profile.youtube_channels,
            since_days=profile.rss_since_days,
            max_per_channel=profile.youtube_max_per_channel,
        )
    print(f"    {len(items)} items bruts collectés")

    if not dry_run:
        print("2/6 — Déduplication...")
        items = deduplicate(items, db_path=db_path)
        print(f"    {len(items)} nouveaux items")
    else:
        print("2/6 — Déduplication ignorée (dry-run)")

    print("3/6 — Pré-filtrage thématique...")
    items = pre_filter(items, profile.topics, threshold=0.08)
    print(f"    {len(items)} items après filtre")

    if dry_run:
        print("4/6 — Extraction et analyse ignorées (dry-run)")
        print("5/6 — Deepdive ignoré (dry-run)")
        print("6/6 — Dry-run terminé.")
        return []

    print("4/6 — Extraction full-text (Jina Reader)...")
    fulltext: dict[str, str] = {}
    for item in items:
        if len(item.summary) < 100:
            fulltext[item.uid] = fetch_fulltext(item.url)
    print(f"    {len(fulltext)} full-texts extraits")

    print("5/6 — Analyse Claude (batch)...")
    model_batch = os.environ["CLAUDE_MODEL_BATCH"]
    scored_all: list[ScoredItem] = []
    batch_size = profile.claude_batch_size
    total_batches = max(1, (len(items) - 1) // batch_size + 1)
    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        scored_all += analyze_batch(batch, profile, fulltext, model=model_batch)
        print(f"    Batch {i // batch_size + 1}/{total_batches} analysé")

    print("6/6 — Deepdive des articles top...")
    if enable_deepdive:
        scored_all = run_deepdives(
            scored_all,
            profile,
            model=os.environ["CLAUDE_MODEL_DEEPDIVE"],
            threshold=profile.deepdive_threshold,
        )
    else:
        print("    Deepdive désactivé.")

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = date.today().strftime("%Y-W%W")

    html = generate_html_briefing(scored_all, profile)
    md = generate_markdown_briefing(scored_all, profile)

    (output_dir / f"{stem}.html").write_text(html, encoding="utf-8")
    md_path = output_dir / f"{stem}.md"
    md_path.write_text(md, encoding="utf-8")
    print(f"Briefing sauvegardé : {output_dir / stem}.*")

    if publish_path:
        publish_briefing(md_path, publish_path)

    mark_seen(items, db_path)
    persist_scored_items(scored_all, stem, db_path, threshold=profile.threshold)

    if export_semaine:
        exporter_semaine(scored_all, export_semaine, profile.threshold, date.today())

    if email_to:
        send_email(html, to=email_to, subject=f"Veille tech {stem}")

    return scored_all


def run_quotidien(data_path: Path, db_path: str) -> None:
    """Génère la veille du jour, la dépose en WebDAV et la conserve en base.

    La veille précédente reste intacte (WebDAV et fichiers locaux) si la
    génération ou la publication échoue. Si la génération échoue, elle est
    refaite une fois après ``ATTENTE_REESSAI_S`` secondes ; un second échec
    est un simple avertissement : rien n'est publié et aucune exception n'est
    levée.

    Args:
        data_path: Dossier de données ; la veille est écrite dans
            ``quotidien/``.
        db_path: Chemin vers la base SQLite (table ``entrees``).

    Raises:
        KeyError: Si ``CLAUDE_MODEL_QUOTIDIEN`` n'est pas définie.
    """
    modele = os.environ["CLAUDE_MODEL_QUOTIDIEN"]
    url = os.environ.get("VEILLE_JSON_URL")
    utilisateur = os.environ.get("NEXTCLOUD_USER", "")
    mot_de_passe = os.environ.get("NEXTCLOUD_APP_PASSWORD", "")
    dossier = data_path / "quotidien"
    dossier.mkdir(parents=True, exist_ok=True)
    courante = dossier / "veille.json"

    if url:
        precedente = lire_webdav(url, utilisateur, mot_de_passe)
    elif courante.exists():
        precedente = json.loads(courante.read_text(encoding="utf-8"))
    else:
        precedente = {"generated_at": "", "items": [], "recent_topics": []}

    maintenant = datetime.now().astimezone()
    client = anthropic.Anthropic()
    veille, ok = generer(client, modele, precedente, maintenant)
    if not ok:
        time.sleep(ATTENTE_REESSAI_S)
        veille, ok = generer(client, modele, precedente, maintenant)
    if not ok:
        logging.warning(
            "quotidien: aucune veille du jour après nouvelle tentative, "
            "veille précédente gardée."
        )
        return

    contenu = json.dumps(veille, ensure_ascii=False, indent=2).encode("utf-8")
    jour = maintenant.strftime("%Y-%m-%d")
    if url:
        publier_webdav(contenu, url, utilisateur, mot_de_passe)
    courante.write_bytes(contenu)
    (dossier / f"{jour}.json").write_bytes(contenu)
    ajoutees = enregistrer_entrees(veille["items"], "brief", jour, db_path)
    print(f"Veille du jour : {len(veille['items'])} sujets, {ajoutees} nouveaux.")
    envoyer_veille(veille["items"])


def main() -> None:
    """Point d'entrée CLI enregistré dans ``pyproject.toml``."""
    parser = argparse.ArgumentParser(
        description="Agent de veille technologique hebdomadaire"
    )
    parser.add_argument(
        "--email",
        metavar="ADRESSE",
        help="Envoyer le briefing à cette adresse email (Gmail)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collecter et filtrer sans appeler Claude ni écrire en base",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        metavar="CHEMIN",
        help="Dossier de sortie des briefings (défaut : data/briefings/)",
    )
    parser.add_argument(
        "--publish-path",
        metavar="CHEMIN",
        help="Copier le briefing markdown vers ce répertoire en plus de "
        "output_dir (ex : point de montage vers un vault Obsidian). "
        "Défaut : variable d'environnement PUBLISH_PATH.",
    )
    parser.add_argument(
        "--no-youtube",
        action="store_true",
        help="Désactiver la collecte YouTube",
    )
    parser.add_argument(
        "--no-deepdive",
        action="store_true",
        help="Désactiver le deepdive automatique (articles score >= 9)",
    )
    parser.add_argument(
        "--recap",
        action="store_true",
        help="Générer le recap mensuel Top-K (sans run hebdomadaire)",
    )
    parser.add_argument(
        "--recap-weeks",
        type=int,
        default=None,
        metavar="N",
        help="Fenêtre du recap en semaines (défaut : profile.recap_since_weeks)",
    )
    parser.add_argument(
        "--quotidien",
        action="store_true",
        help="Générer la veille du jour (veille.json, WebDAV) sans run hebdomadaire",
    )
    parser.add_argument(
        "--export-semaine",
        metavar="DOSSIER",
        help="Écrire les articles retenus dans DOSSIER/semaine-<AAAA>-W<WW>.json",
    )
    args = parser.parse_args()
    if args.quotidien and (args.recap or args.dry_run):
        parser.error("--quotidien est exclusif de --recap et --dry-run")

    log_path = _get_package_dir("log")
    data_path = _get_package_dir("data")
    config_path = _get_package_dir("config")

    _setup_logging(log_path)

    db_path = str(data_path / "watch.db")
    output_dir = Path(args.output_dir) if args.output_dir else data_path / "briefings"

    profil_env = os.environ.get("VEILLE_PROFIL")
    profile = load_profile(
        Path(profil_env) if profil_env else config_path / "profile.yaml"
    )

    # L'adresse destinataire : CLI en priorité, sinon variable d'environnement
    email_to = args.email or os.environ.get("GMAIL_TO") or None
    publish_path = args.publish_path or os.environ.get("PUBLISH_PATH")

    try:
        if args.quotidien:
            run_quotidien(data_path, db_path)
        elif args.recap:
            since_weeks = args.recap_weeks or profile.recap_since_weeks
            print(f"Génération du recap mensuel ({since_weeks} semaines)...")
            generate_monthly_recap(
                db_path=db_path,
                profile=profile,
                output_dir=output_dir,
                since_weeks=since_weeks,
                email_to=email_to,
            )
        else:
            run(
                profile=profile,
                db_path=db_path,
                output_dir=output_dir,
                email_to=email_to,
                publish_path=publish_path,
                dry_run=args.dry_run,
                enable_youtube=not args.no_youtube,
                enable_deepdive=not args.no_deepdive,
                export_semaine=(
                    Path(args.export_semaine) if args.export_semaine else None
                ),
            )
    except Exception:
        logging.exception("Erreur fatale lors de l'exécution de l'agent.")
        sys.exit(1)


if __name__ == "__main__":
    main()
