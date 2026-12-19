"""Export JSON des articles retenus de la semaine."""

import json
import os
from datetime import date
from pathlib import Path

from veille_agent.bin.analyst import ScoredItem


def exporter_semaine(
    scored_items: list[ScoredItem], dossier: Path, threshold: float, jour: date
) -> Path:
    """Écrit les articles dont la note atteint le seuil dans un fichier JSON.

    L'écriture est atomique (fichier temporaire puis renommage).

    Args:
        scored_items: Articles analysés.
        dossier: Dossier de destination (créé s'il n'existe pas).
        threshold: Note minimale pour être retenu (``profile.threshold``).
        jour: Jour dont la semaine ISO nomme le fichier.

    Returns:
        Le chemin ``dossier/semaine-<AAAA>-W<WW>.json``.

    Examples:
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as d:
        ...     exporter_semaine([], Path(d), 6.0, date(2026, 12, 19)).name
        'semaine-2026-W51.json'
    """
    articles = [
        {
            "uid": s.item.uid,
            "titre": s.item.title,
            "url": s.item.url,
            "source": s.item.source,
            "note": s.relevance,
            "resume": s.summary_fr,
            "idee_poc": s.poc_idea,
            "tags": s.tags,
            "pourquoi": s.why_relevant,
            "deepdive": s.deepdive,
        }
        for s in scored_items
        if s.relevance >= threshold
    ]
    dossier.mkdir(parents=True, exist_ok=True)
    cible = dossier / f"semaine-{jour.strftime('%G-W%V')}.json"
    temporaire = cible.with_suffix(".json.tmp")
    temporaire.write_text(
        json.dumps(articles, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporaire, cible)
    return cible
