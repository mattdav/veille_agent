"""Tests de la veille du jour (client factice, httpx.MockTransport)."""

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
from typing import Any

import httpx
import pytest
from pytest import MonkeyPatch

import veille_agent.__main__ as main_module
from veille_agent.bin import quotidien as q
from veille_agent.bin import telegram

MAINTENANT = datetime(2026, 12, 3, 6, 30)
PREC = {"generated_at": "x", "items": [{"topic": "ancien"}], "recent_topics": ["a"]}


class Client:
    """Faux client Anthropic ; ``reponses`` rend une suite avec ``stop_reason``."""

    def __init__(
        self,
        texte: str = "",
        erreur: Exception | None = None,
        reponses: list[tuple[str, str]] | None = None,
    ) -> None:
        self.texte, self.erreur, self.appel = texte, erreur, {}
        self.reponses, self.appels = list(reponses or []), 0
        self.vus: list[list[Any]] = []
        self.messages = self

    def create(self, **kw: object) -> N:
        self.appel = kw
        self.appels += 1
        self.vus.append(list(kw["messages"]))
        if self.erreur:
            raise self.erreur
        if self.reponses:
            texte, arret = self.reponses.pop(0)
            return N(content=[N(type="text", text=texte)], stop_reason=arret)
        return N(content=[N(type="text", text=self.texte)])


def _items(n: int = 3) -> list[dict[str, str]]:
    return [
        {"topic": f"t{i}", "title": f" Titre {i} ", "summary": "s", "action": "a",
         "url": f"https://ex.org/{i}", "extra": "x"}
        for i in range(n)
    ]  # fmt: skip


def test_prompt_exclusion_conditionnelle() -> None:
    assert "DÉJÀ traités" not in q.construire_prompt("03/12/2026", [])
    p = q.construire_prompt("03/12/2026", ["A", "B"])
    assert "A ; B." in p and "03/12/2026" in p


def test_generer_succes_nettoie_les_items() -> None:
    client = Client("avant " + json.dumps(_items(7)) + " après")
    veille, ok = q.generer(client, "m", PREC, MAINTENANT)
    assert ok and len(veille["items"]) == 5
    assert set(veille["items"][0]) == {"topic", "title", "summary", "action", "url"}
    assert veille["items"][0]["title"] == "Titre 0"
    assert veille["recent_topics"][-1] == "a"
    assert client.appel["max_tokens"] == 8000


def test_generer_fenetre_limitee() -> None:
    prec = {"recent_topics": [f"s{i}" for i in range(30)]}
    veille, _ = q.generer(Client(json.dumps(_items())), "m", prec, MAINTENANT)
    assert len(veille["recent_topics"]) == q.FENETRE_SUJETS


@pytest.mark.parametrize(
    "client",
    [Client(erreur=RuntimeError("x")), Client("pas de json"), Client("[]"),
     Client("[{bad]"), Client('[{"topic": "sans titre"}, 3]')],
)  # fmt: skip
def test_generer_echec_preserve_precedente(client: Client) -> None:
    veille, ok = q.generer(client, "m", PREC, MAINTENANT)
    assert not ok and veille is PREC


def test_generer_reprend_apres_pause_turn() -> None:
    client = Client(
        reponses=[("en cours", "pause_turn"), (json.dumps(_items()), "end_turn")]
    )
    veille, ok = q.generer(client, "m", PREC, MAINTENANT)
    assert ok and len(veille["items"]) == 3
    assert client.appels == 2
    assert [m["role"] for m in client.vus[1]] == ["user", "assistant"]
    assert client.vus[1][1]["content"][0].text == "en cours"


def test_generer_reprises_plafonnees() -> None:
    client = Client(reponses=[("x", "pause_turn")] * 10)
    veille, ok = q.generer(client, "m", PREC, MAINTENANT)
    assert not ok and veille is PREC
    assert client.appels == 1 + q.REPRISES_MAX


def test_generer_journalise_motif_arret(caplog: pytest.LogCaptureFixture) -> None:
    client = Client(reponses=[("aucun tableau ici", "max_tokens")])
    with caplog.at_level("WARNING"):
        _, ok = q.generer(client, "m", PREC, MAINTENANT)
    assert not ok
    assert "max_tokens" in caplog.text and "aucun tableau ici" in caplog.text


def test_lire_webdav() -> None:
    def tr(code: int, corps: str = "") -> httpx.MockTransport:
        return httpx.MockTransport(lambda r: httpx.Response(code, text=corps))

    def lire(t: httpx.MockTransport) -> dict[str, object]:
        return q.lire_webdav("https://nc.test/v", "u", "p", transport=t)

    assert lire(tr(404))["items"] == []
    assert lire(tr(200, "illisible"))["items"] == []
    assert lire(tr(200, "[1]"))["items"] == []
    assert lire(tr(200, '{"items": [1]}'))["items"] == [1]
    with pytest.raises(httpx.HTTPStatusError):
        lire(tr(500))


def test_publier_webdav() -> None:
    vu: dict[str, object] = {}

    def h(req: httpx.Request) -> httpx.Response:
        vu.update(
            m=req.method, a=req.headers["authorization"], ct=req.headers["content-type"]
        )
        return httpx.Response(201)

    q.publier_webdav(
        b"{}", "https://nc.test/v", "u", "p", transport=httpx.MockTransport(h)
    )
    assert vu["m"] == "PUT" and str(vu["a"]).startswith("Basic ")
    assert vu["ct"] == "application/json"
    with pytest.raises(httpx.HTTPStatusError):
        q.publier_webdav(
            b"{}", "https://nc.test/v", "u", "p",
            transport=httpx.MockTransport(lambda r: httpx.Response(400)),
        )  # fmt: skip


def test_enregistrer_entrees_idempotent(tmp_path: Path) -> None:
    db = str(tmp_path / "w.db")
    items = _items() + [{"title": "sans url"}]
    assert q.enregistrer_entrees(items, "brief", "2026-12-03", db) == 4
    assert q.enregistrer_entrees(items, "brief", "2026-12-03", db) == 0
    n = sqlite3.connect(db).execute("select count(*) from entrees").fetchone()[0]
    assert n == 4


def test_get_package_dir_variable(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VEILLE_LOG_DIR", str(tmp_path / "logs"))
    assert main_module._get_package_dir("log") == tmp_path / "logs"


def _env(monkeypatch: MonkeyPatch, url: str | None) -> None:
    monkeypatch.setenv("CLAUDE_MODEL_QUOTIDIEN", "m")
    monkeypatch.delenv("VEILLE_JSON_URL", raising=False)
    if url:
        monkeypatch.setenv("VEILLE_JSON_URL", url)
    monkeypatch.setattr(
        main_module.anthropic, "Anthropic", lambda: Client(json.dumps(_items()))
    )


def test_run_quotidien_local(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, None)
    main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))
    courante = json.loads((tmp_path / "quotidien" / "veille.json").read_text("utf-8"))
    assert len(courante["items"]) == 3
    assert len(list((tmp_path / "quotidien").glob("2*.json"))) == 1
    # second passage : repart de la veille locale
    main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))


def test_quotidien_envoie_un_message_par_sujet(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, None)
    monkeypatch.setenv("TELEGRAM_VEILLE_JETON", "jeton")
    monkeypatch.setenv("TELEGRAM_VEILLE_CHAT", "chat")
    messages: list[dict[str, Any]] = []

    def handler(requete: httpx.Request) -> httpx.Response:
        messages.append(json.loads(requete.content))
        return httpx.Response(200, json={"ok": True})

    vrai_client = httpx.Client
    monkeypatch.setattr(
        telegram.httpx,
        "Client",
        lambda **kw: vrai_client(transport=httpx.MockTransport(handler)),
    )
    main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))
    assert len(messages) == 3
    assert all(m["reply_markup"]["inline_keyboard"] for m in messages)
    uids = [
        r[0] for r in sqlite3.connect(tmp_path / "w.db").execute("SELECT uid FROM entrees")
    ]
    datas = {m["reply_markup"]["inline_keyboard"][0][0]["callback_data"] for m in messages}
    assert datas == {"veille:" + u[:16] for u in uids}


def test_run_quotidien_webdav(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, "https://nc.test/v")
    envoyes: list[str] = []

    def lire(*_a: object, **_k: object) -> dict[str, object]:
        return {"recent_topics": []}

    monkeypatch.setattr(main_module, "lire_webdav", lire)
    monkeypatch.setattr(
        main_module, "publier_webdav", lambda c, *_a: envoyes.append(c.decode())
    )
    main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))
    assert len(envoyes) == 1


def test_run_quotidien_reessaie_une_fois(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, "https://nc.test/v")
    monkeypatch.setattr(main_module, "ATTENTE_REESSAI_S", 0)
    monkeypatch.setattr(main_module, "lire_webdav", lambda *_a: dict(PREC))
    client = Client(reponses=[("rien", "end_turn"), (json.dumps(_items()), "end_turn")])
    monkeypatch.setattr(main_module.anthropic, "Anthropic", lambda: client)
    publie: list[bytes] = []
    monkeypatch.setattr(main_module, "publier_webdav", lambda c, *_a: publie.append(c))
    main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))
    assert client.appels == 2 and len(publie) == 1


def test_run_quotidien_echec_ne_touche_rien(
    monkeypatch: MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _env(monkeypatch, "https://nc.test/v")
    monkeypatch.setattr(main_module, "ATTENTE_REESSAI_S", 0)
    monkeypatch.setattr(main_module, "lire_webdav", lambda *_a: dict(PREC))
    monkeypatch.setattr(main_module.anthropic, "Anthropic", lambda: Client("rien"))
    publie = []
    monkeypatch.setattr(main_module, "publier_webdav", lambda *_a: publie.append(1))
    with caplog.at_level("WARNING"):
        main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))
    assert not publie and not (tmp_path / "quotidien" / "veille.json").exists()
    assert "aucune veille du jour après nouvelle tentative" in caplog.text


def test_run_quotidien_modele_obligatoire(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CLAUDE_MODEL_QUOTIDIEN", raising=False)
    with pytest.raises(KeyError):
        main_module.run_quotidien(tmp_path, str(tmp_path / "w.db"))


def test_main_quotidien(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "argv", ["veille_agent", "--quotidien"])
    monkeypatch.setattr(main_module, "_setup_logging", lambda *_: None)
    monkeypatch.setattr(main_module, "load_profile", lambda *_: None)
    appels: list[Path] = []
    monkeypatch.setattr(main_module, "run_quotidien", lambda d, _db: appels.append(d))
    monkeypatch.setenv("VEILLE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VEILLE_PROFIL", str(tmp_path / "p.yaml"))
    main_module.main()
    assert appels == [tmp_path]


def test_main_quotidien_sans_sujet_code_0(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", ["veille_agent", "--quotidien"])
    monkeypatch.setattr(main_module, "_setup_logging", lambda *_: None)
    monkeypatch.setattr(main_module, "load_profile", lambda *_: None)
    monkeypatch.setattr(main_module, "ATTENTE_REESSAI_S", 0)
    _env(monkeypatch, None)
    client = Client("rien")
    monkeypatch.setattr(main_module.anthropic, "Anthropic", lambda: client)
    monkeypatch.setenv("VEILLE_DATA_DIR", str(tmp_path))
    main_module.main()
    assert client.appels == 2


def test_main_quotidien_echec_code_1(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "argv", ["veille_agent", "--quotidien"])
    monkeypatch.setattr(main_module, "_setup_logging", lambda *_: None)
    monkeypatch.setattr(main_module, "load_profile", lambda *_: None)
    monkeypatch.setenv("VEILLE_DATA_DIR", str(tmp_path))

    def boom(*_a: object) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(main_module, "run_quotidien", boom)
    with pytest.raises(SystemExit) as e:
        main_module.main()
    assert e.value.code == 1


def test_quotidien_exclusif(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["veille_agent", "--quotidien", "--recap"])
    with pytest.raises(SystemExit) as e:
        main_module.main()
    assert e.value.code == 2
