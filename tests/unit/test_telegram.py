"""Tests de l'envoi Telegram (httpx.MockTransport, aucun réseau)."""

import json
import logging

import httpx
import pytest
from pytest import MonkeyPatch

from veille_agent.bin import telegram

ITEM = {
    "topic": "t",
    "title": "Titre du sujet",
    "summary": "Le fait concret.",
    "action": "Essayer en POC.",
    "url": "https://ex.org/a",
}


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler)


def test_message_sujet_contient_titre_resume_et_url() -> None:
    texte, _ = telegram.construire_message(ITEM)
    assert texte.splitlines()[0] == "Titre du sujet"
    assert "Le fait concret." in texte
    assert "Appliquer : Essayer en POC." in texte
    assert texte.endswith("https://ex.org/a")


def test_bouton_researcher_callback_borne_a_64_octets() -> None:
    _, clavier = telegram.construire_message(ITEM)
    (bouton,) = clavier["inline_keyboard"][0]
    assert bouton["text"] == "Pour le researcher"
    data = bouton["callback_data"]
    assert data.startswith("veille:") and len(data) == len("veille:") + 16
    assert len(data.encode()) <= 64


def test_envoi_sans_reglage_ne_fait_rien(
    monkeypatch: MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("TELEGRAM_VEILLE_JETON", raising=False)
    monkeypatch.setenv("TELEGRAM_VEILLE_CHAT", "chat")
    appels: list[httpx.Request] = []
    client = _client(httpx.MockTransport(lambda r: appels.append(r) or httpx.Response(200)))
    with caplog.at_level(logging.WARNING):
        assert telegram.envoyer_veille([ITEM], client) == 0
    assert appels == []
    assert "aucun envoi" in caplog.text


def test_echec_envoi_est_un_avertissement(
    monkeypatch: MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TELEGRAM_VEILLE_JETON", "SECRET")
    monkeypatch.setenv("TELEGRAM_VEILLE_CHAT", "chat")
    appels: list[httpx.Request] = []

    def handler(requete: httpx.Request) -> httpx.Response:
        appels.append(requete)
        if len(appels) == 1:
            raise httpx.ConnectError("boom", request=requete)
        return httpx.Response(200, json={"ok": False})

    with caplog.at_level(logging.WARNING):
        envoyes = telegram.envoyer_veille([ITEM, ITEM], _client(httpx.MockTransport(handler)))
    assert envoyes == 0
    assert len(appels) == 2  # pas de nouvelle tentative
    assert "SECRET" not in caplog.text


def test_envoi_nominal(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_VEILLE_JETON", "jeton")
    monkeypatch.setenv("TELEGRAM_VEILLE_CHAT", "chat")
    corps: list[dict[str, object]] = []

    def handler(requete: httpx.Request) -> httpx.Response:
        assert requete.url.path == "/botjeton/sendMessage"
        corps.append(json.loads(requete.content))
        return httpx.Response(200, json={"ok": True})

    assert telegram.envoyer_veille([ITEM], _client(httpx.MockTransport(handler))) == 1
    assert corps[0]["chat_id"] == "chat"
    assert "reply_markup" in corps[0]
