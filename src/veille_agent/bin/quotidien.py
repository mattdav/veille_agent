"""Veille du jour : trois sujets via Claude + recherche web, publiés en WebDAV."""

import hashlib
import json
import logging
import sqlite3
from datetime import datetime
from typing import Any

import anthropic
import httpx

logger = logging.getLogger(__name__)

FENETRE_SUJETS = 24
REPRISES_MAX = 3
_CHAMPS = ("topic", "title", "summary", "action", "url")
_VIDE: dict[str, Any] = {"generated_at": "", "items": [], "recent_topics": []}

_PROMPT = """\
Tu es un praticien senior en IA appliquée. Nous sommes le {aujourd_hui}.

Recherche sur le web 3 actualités des 72 dernières heures qui méritent l'attention d'un développeur IA. Thématiques VARIÉES : workflows agentiques (LangGraph, ADK, MCP, agent-to-agent), SLM et modèles frugaux, usages LLM en production (RAG avancé, structured outputs, tool use), benchmarks pratiques, infra et observabilité LLM, outils et libs émergents.

{exclusion}Privilégie la NOUVEAUTÉ et la DIVERSITÉ : trois sujets nettement différents entre eux, et différents des sujets déjà traités.

Sources : HackerNews, Reddit r/LocalLLaMA et r/MachineLearning, GitHub trending, TLDR AI, Simon Willison, The Batch, Hugging Face blog, arXiv applicable.

EXCLU : annonces corporate sans contenu technique, levées de fonds, partenariats.

Rédige en français, phrases complètes, ton professionnel, SANS emoji, SANS préambule.

Réponds UNIQUEMENT par un tableau JSON de 3 objets, rien d'autre autour : [{{"topic":"sujet en 2-4 mots","title":"titre qui dit l'essentiel","summary":"le fait concret en 2-3 phrases","action":"1-2 phrases pratiques","url":"URL source complète"}}]"""

_EXCLUSION = (
    "Sujets DÉJÀ traités ces derniers jours — ne les reprends PAS, sauf "
    "actualité vraiment majeure et nouvelle : {sujets}.\n\n"
)


def construire_prompt(aujourd_hui: str, sujets_recents: list[str]) -> str:
    """Construit le prompt de la veille du jour.

    Args:
        aujourd_hui: Date du jour au format ``JJ/MM/AAAA``.
        sujets_recents: Sujets déjà traités, à ne pas reprendre.

    Returns:
        Le prompt ; la phrase d'exclusion n'y figure que si
        ``sujets_recents`` n'est pas vide.

    Examples:
        >>> "DÉJÀ traités" in construire_prompt("03/12/2026", [])
        False
        >>> "MCP ; RAG." in construire_prompt("03/12/2026", ["MCP", "RAG"])
        True
    """
    exclusion = (
        _EXCLUSION.format(sujets=" ; ".join(sujets_recents)) if sujets_recents else ""
    )
    return _PROMPT.format(aujourd_hui=aujourd_hui, exclusion=exclusion)


def _lire_items(texte: str) -> list[dict[str, str]]:
    """Extrait les sujets du tableau JSON compris entre ``[`` et ``]``."""
    debut, fin = texte.find("["), texte.rfind("]")
    if debut < 0 or fin < debut:
        return []
    brut = json.loads(texte[debut : fin + 1])
    items = [
        {c: str(e.get(c) or "").strip() for c in _CHAMPS}
        for e in brut
        if isinstance(e, dict)
    ]
    return [i for i in items if i["title"]][:5]


def generer(
    client: anthropic.Anthropic,
    modele: str,
    precedente: dict[str, Any],
    maintenant: datetime,
) -> tuple[dict[str, Any], bool]:
    """Génère la veille du jour avec Claude et la recherche web.

    Args:
        client: Client Anthropic.
        modele: Identifiant du modèle Claude.
        precedente: Veille précédente (contrat ``veille.json``).
        maintenant: Instant de génération.

    Returns:
        ``(veille, True)`` en cas de succès ; ``(precedente, False)``, sans
        la modifier, si l'appel échoue ou si aucun sujet n'est exploitable.
        Un tour suspendu (``pause_turn``) est repris au plus ``REPRISES_MAX``
        fois.

    Examples:
        >>> from types import SimpleNamespace as N
        >>> class Faux:
        ...     messages = N(create=lambda **kw: N(content=[N(
        ...         type="text", text='[{"topic": "T", "title": "Titre"}]')]))
        >>> v, ok = generer(Faux(), "m", {"recent_topics": ["A"]},
        ...                 datetime(2026, 12, 3, 6, 30))
        >>> ok, v["recent_topics"]
        (True, ['T', 'A'])
    """
    recents: list[str] = list(precedente.get("recent_topics", []))
    prompt = construire_prompt(maintenant.strftime("%d/%m/%Y"), recents)
    messages: list[anthropic.types.MessageParam] = [{"role": "user", "content": prompt}]
    reprises = 0
    try:
        while True:
            reponse = client.messages.create(
                model=modele,
                max_tokens=8000,
                tools=[
                    {"type": "web_search_20250305", "name": "web_search", "max_uses": 5}
                ],
                messages=messages,
            )
            if (
                getattr(reponse, "stop_reason", None) != "pause_turn"
                or reprises >= REPRISES_MAX
            ):
                break
            reprises += 1
            messages = [
                *messages,
                {"role": "assistant", "content": reponse.content},
            ]
        texte = "".join(b.text for b in reponse.content if b.type == "text")
        items = _lire_items(texte)
    except Exception:
        logger.exception("quotidien: génération impossible, veille précédente gardée.")
        return precedente, False
    if not items:
        logger.warning(
            "quotidien: aucun sujet exploitable (stop_reason=%s, reprises=%d, "
            "texte: %s), veille précédente gardée.",
            getattr(reponse, "stop_reason", None),
            reprises,
            texte[:300] or "texte vide",
        )
        return precedente, False
    nouveaux = [i["topic"] or i["title"] for i in items]
    return {
        "generated_at": maintenant.isoformat(),
        "items": items,
        "recent_topics": (nouveaux + recents)[:FENETRE_SUJETS],
    }, True


def lire_webdav(
    url: str,
    utilisateur: str,
    mot_de_passe: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Lit ``veille.json`` par WebDAV (GET, authentification basique).

    Args:
        url: URL du fichier.
        utilisateur: Identifiant WebDAV.
        mot_de_passe: Mot de passe d'application.
        transport: Transport httpx (tests).

    Returns:
        La veille, ou une veille vide si le fichier est absent (404) ou
        illisible. Toute autre erreur HTTP lève une exception.

    Examples:
        >>> t = httpx.MockTransport(lambda r: httpx.Response(404))
        >>> lire_webdav("https://nc.test/v.json", "u", "p", transport=t)["items"]
        []
    """
    with httpx.Client(transport=transport, timeout=30) as http:
        reponse = http.get(url, auth=(utilisateur, mot_de_passe))
    if reponse.status_code == 404:
        return dict(_VIDE)
    reponse.raise_for_status()
    try:
        donnees = reponse.json()
    except ValueError:
        return dict(_VIDE)
    return donnees if isinstance(donnees, dict) else dict(_VIDE)


def publier_webdav(
    contenu: bytes,
    url: str,
    utilisateur: str,
    mot_de_passe: str,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Dépose ``veille.json`` par WebDAV (PUT, authentification basique).

    Args:
        contenu: Corps JSON encodé.
        url: URL de destination.
        utilisateur: Identifiant WebDAV.
        mot_de_passe: Mot de passe d'application.
        transport: Transport httpx (tests).

    Raises:
        httpx.HTTPStatusError: Si la réponse a un code 400 ou plus.

    Examples:
        >>> t = httpx.MockTransport(lambda r: httpx.Response(201))
        >>> publier_webdav(b"{}", "https://nc.test/v.json", "u", "p", transport=t)
    """
    with httpx.Client(transport=transport, timeout=30) as http:
        reponse = http.put(
            url,
            content=contenu,
            headers={"Content-Type": "application/json"},
            auth=(utilisateur, mot_de_passe),
        )
    reponse.raise_for_status()


def uid_entree(item: dict[str, str]) -> str:
    """Calcule l'``uid`` d'un sujet : SHA-256 de son URL, sinon de son titre.

    Args:
        item: Sujet (champs ``url`` et ``title``).

    Returns:
        L'empreinte hexadécimale de 64 caractères.

    Examples:
        >>> len(uid_entree({"title": "T"}))
        64
    """
    return hashlib.sha256(
        (item.get("url", "") or item.get("title", "")).encode()
    ).hexdigest()


def enregistrer_entrees(
    items: list[dict[str, str]], source: str, date: str, db_path: str
) -> int:
    """Conserve les sujets du jour dans la table ``entrees``.

    Args:
        items: Sujets (champs ``title``, ``summary``, ``url``).
        source: Origine des entrées (ex : ``brief``).
        date: Date au format ``AAAA-MM-JJ``.
        db_path: Chemin de la base SQLite.

    Returns:
        Le nombre de lignes ajoutées (les doublons sont ignorés).

    Examples:
        >>> import tempfile, os
        >>> with tempfile.TemporaryDirectory() as d:
        ...     enregistrer_entrees([{"title": "T"}], "brief", "2026-12-03",
        ...                         os.path.join(d, "w.db"))
        1
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS entrees (uid TEXT PRIMARY KEY, date TEXT, "
            "source TEXT, titre TEXT, resume TEXT, url TEXT)"
        )
        avant = conn.total_changes
        for i in items:
            url, titre = i.get("url", ""), i.get("title", "")
            uid = uid_entree(i)
            conn.execute(
                "INSERT OR IGNORE INTO entrees VALUES (?, ?, ?, ?, ?, ?)",
                (uid, date, source, titre, i.get("summary", ""), url),
            )
        conn.commit()
        return conn.total_changes - avant
    finally:
        conn.close()
