"""Envoi de la veille du jour sur Telegram, un message par sujet."""

import logging
import os
from typing import Any

import httpx

from veille_agent.bin.quotidien import uid_entree

logger = logging.getLogger(__name__)

LIBELLE_BOUTON = "Pour le researcher"
_PREFIXE_CALLBACK = "veille:"
_LONGUEUR_UID = 16
_API = "https://api.telegram.org"


def construire_message(item: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """Construit le texte d'un sujet et son clavier en ligne.

    Args:
        item: Sujet de la veille (champs ``title``, ``summary``, ``action``,
            ``url``).

    Returns:
        Le texte (titre, résumé, « Appliquer : », URL) et le clavier à un
        bouton dont ``callback_data`` est ``veille:`` suivi des 16 premiers
        caractères de l'``uid`` de la table ``entrees``.

    Examples:
        >>> t, c = construire_message({"title": "T", "summary": "S", "url": "u"})
        >>> t.splitlines()[0]
        'T'
        >>> c["inline_keyboard"][0][0]["text"]
        'Pour le researcher'
    """
    lignes = [item.get("title", ""), "", item.get("summary", "")]
    if item.get("action"):
        lignes += ["", f"Appliquer : {item['action']}"]
    if item.get("url"):
        lignes += ["", item["url"]]
    data = _PREFIXE_CALLBACK + uid_entree(item)[:_LONGUEUR_UID]
    clavier = {"inline_keyboard": [[{"text": LIBELLE_BOUTON, "callback_data": data}]]}
    return "\n".join(lignes), clavier


def envoyer_veille(
    items: list[dict[str, str]], client: httpx.Client | None = None
) -> int:
    """Envoie chaque sujet en un message ``sendMessage`` avec son bouton.

    Réglages : ``TELEGRAM_VEILLE_JETON`` et ``TELEGRAM_VEILLE_CHAT``. Si l'un
    manque, rien n'est envoyé (avertissement). Un échec d'envoi (réseau,
    réponse non ``ok``) est un avertissement, sans nouvelle tentative.

    Args:
        items: Sujets de la veille.
        client: Client httpx (tests) ; un client par défaut sinon.

    Returns:
        Le nombre de messages envoyés.

    Examples:
        >>> envoyer_veille([])
        0
    """
    jeton = os.environ.get("TELEGRAM_VEILLE_JETON")
    chat = os.environ.get("TELEGRAM_VEILLE_CHAT")
    if not jeton or not chat:
        logger.warning(
            "telegram: TELEGRAM_VEILLE_JETON ou TELEGRAM_VEILLE_CHAT absent, "
            "aucun envoi."
        )
        return 0
    http = client or httpx.Client(timeout=30)
    envoyes = 0
    try:
        for item in items:
            texte, clavier = construire_message(item)
            try:
                reponse = http.post(
                    f"{_API}/bot{jeton}/sendMessage",
                    json={
                        "chat_id": chat,
                        "text": texte,
                        "reply_markup": clavier,
                    },
                )
                ok = reponse.status_code < 400 and reponse.json().get("ok") is True
            except (httpx.HTTPError, ValueError) as exc:
                # le message d'une erreur httpx peut contenir l'URL, donc le jeton
                logger.warning("telegram: envoi impossible (%s).", type(exc).__name__)
                continue
            if ok:
                envoyes += 1
            else:
                logger.warning(
                    "telegram: réponse non ok (HTTP %d), sujet non envoyé.",
                    reponse.status_code,
                )
    finally:
        if client is None:
            http.close()
    return envoyes
