"""Name matching, catalog lookup and re-login of the Bring client."""

import asyncio

import pytest
from bring_api.exceptions import BringAuthException

from bring_mcp.bring_client import BringClient, Item, find, merge_spec, normalize


@pytest.mark.parametrize(
    ("a", "b"),
    [("Œufs", "oeuf"), ("Tomates", "tomate"), ("Crème fraîche", "creme fraiche"), ("Noix", "noix"), ("LAIT", "lait")],
)
def test_normalize_matches_variants(a, b):
    assert normalize(a) == normalize(b)


def test_normalize_keeps_short_words():
    assert normalize("gaz") == "gaz" and normalize("bus") == "bus"


def test_find():
    items = [Item("1", "Tomates", ""), Item("2", "Lait", "")]
    assert find(items, "tomate").uuid == "1"
    assert find(items, "beurre") is None


@pytest.mark.parametrize(
    ("old", "new", "merged"),
    [("", "6", "6"), ("6", "", "6"), ("6", "6", "6"), ("1 L", "2 L", "1 L + 2 L"), ("bio", "BIO", "BIO")],
)
def test_merge_spec(old, new, merged):
    assert merge_spec(old, new) == merged


class FakeBring:
    """Stands in for bring_api.Bring, including the private attributes the client reads."""

    def __init__(self, locale="fr-FR", fail_once=False):
        self._Bring__translations = {"fr-FR": {"Eier": "Oeufs", "Tomaten": "Tomates", "Milch": "Lait"}}
        self.user_list_settings = {"u1": {"listArticleLanguage": locale}}
        self.reloads = 0
        self.lists = [("Courses", "u1")]
        self._locale = locale
        self.fail_once = fail_once
        self.calls = 0

    def _Bring__locale(self, list_uuid):
        return self._locale

    def _Bring__translate(self, item_id, *, to_locale):
        return item_id if to_locale == "de-CH" else self._Bring__translations[to_locale].get(item_id, item_id)

    async def reload_user_list_settings(self):
        self.reloads += 1
        self.user_list_settings["u2"] = {"listArticleLanguage": self._locale}

    async def reload_article_translations(self):
        pass

    async def load_lists(self):
        self.calls += 1
        if self.fail_once:
            self.fail_once = False
            raise BringAuthException("expired")

        lists = [type("L", (), {"name": name, "listUuid": uuid})() for name, uuid in self.lists]
        return type("R", (), {"lists": lists})()


def test_session_keeps_idle_connections_open(monkeypatch):
    """Consecutive tool calls reuse the connection to Bring instead of reconnecting after 15 s."""
    from bring_mcp import bring_client

    class LoggedIn:
        def __init__(self, session, email, password):
            pass

        async def login(self):
            pass

    monkeypatch.setattr(bring_client, "Bring", LoggedIn)

    async def run():
        client = BringClient("me@example.com", "pw", None)
        await client.bring()
        kept = client._session.connector._keepalive_timeout
        await client.close()
        return kept

    assert asyncio.run(run()) == bring_client.KEEPALIVE_SECONDS > 15


def _client_with(*fakes):
    client = BringClient("me@example.com", "pw", None)
    queue = list(fakes)

    async def bring():
        if client._bring is None:
            client._bring = queue.pop(0)
        return client._bring

    async def close():
        client._bring = None

    client.bring = bring
    client.close = close
    return client


def test_catalog_name_uses_list_language():
    client = _client_with(FakeBring())
    assert asyncio.run(client.catalog_name("u1", "œuf")) == "Oeufs"
    assert asyncio.run(client.catalog_name("u1", " Quinoa ")) == "Quinoa"


def test_catalog_name_for_swiss_german_list_uses_catalog_keys():
    client = _client_with(FakeBring(locale="de-CH"))
    assert asyncio.run(client.catalog_name("u1", "eier")) == "Eier"


def test_catalog_for_swiss_german_list_without_any_table():
    fake = FakeBring(locale="de-CH")
    fake._Bring__translations = {}  # account with de-CH lists only: bring-api loads nothing
    client = _client_with(fake)
    assert asyncio.run(client.catalog_name("u1", "tomaten")) == "Tomaten"


def test_relogin_once_when_session_expired():
    first, second = FakeBring(fail_once=True), FakeBring()
    client = _client_with(first, second)
    assert asyncio.run(client.lists()) == [{"name": "Courses", "uuid": "u1"}]
    assert first.calls == 1 and second.calls == 1


def test_failed_login_is_not_retried():
    client = BringClient("me@example.com", "wrong", None)
    attempts = 0

    async def bring():
        nonlocal attempts
        attempts += 1
        raise BringAuthException("bad credentials")

    client.bring = bring
    with pytest.raises(BringAuthException):
        asyncio.run(client.lists())
    assert attempts == 1


def test_from_env_requires_credentials(monkeypatch):
    monkeypatch.delenv("BRING_EMAIL", raising=False)
    monkeypatch.delenv("BRING_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        BringClient.from_env()


def test_catalog_name_translates_other_languages():
    client = _client_with(FakeBring())
    assert asyncio.run(client.catalog_name("u1", "Milk")) == "Lait"
    assert asyncio.run(client.catalog_name("u1", "eggs")) == "Oeufs"
    assert asyncio.run(client.catalog_name("u1", "Lait")) == "Lait"


def test_catalog_name_does_not_return_keys_for_unknown_list_language():
    client = _client_with(FakeBring(locale="xx-XX"))
    assert asyncio.run(client.catalog_name("u1", "Milk")) == "Milk"


def test_lookup_matches_an_item_named_in_another_language():
    client = _client_with(FakeBring())
    items = [Item("1", "Lait", "1 L"), Item("2", "Oeufs", "")]
    assert asyncio.run(client.lookup("u1", items, "milk")).uuid == "1"
    assert asyncio.run(client.lookup("u1", items, "Oeuf")).uuid == "2"
    assert asyncio.run(client.lookup("u1", items, "Butter")) is None


def test_list_created_after_login_reloads_settings_once():
    fake = FakeBring()
    fake.lists.append(("Demo", "u2"))
    client = _client_with(fake)
    assert asyncio.run(client.resolve_list("Demo")) == ("u2", "Demo")
    assert asyncio.run(client.resolve_list("demo")) == ("u2", "Demo")
    assert asyncio.run(client.resolve_list("Courses")) == ("u1", "Courses")
    assert fake.reloads == 1


# --- spoken names, against the catalog bring-api ships (Italian and English lists) ---

def _shipped(locale: str) -> dict[str, str]:
    import json
    from importlib import resources

    return json.loads((resources.files("bring_api") / "locales" / f"articles.{locale}.json").read_text("utf-8"))


def _bilingual_client(list_locale: str) -> BringClient:
    fake = FakeBring(list_locale)
    fake._Bring__translations = {"it-IT": _shipped("it-IT"), "en-GB": _shipped("en-GB")}
    fake.user_locale = "it-IT"
    return _client_with(fake)


SPOKEN = [
    # (said, on an Italian list, on an English list): item, qualifier moved to the spec
    ("pomodoro", ("Pomodori", ""), ("Tomatoes", "")),
    ("tomato", ("Pomodori", ""), ("Tomatoes", "")),
    ("uovo", ("Uova", ""), ("Eggs", "")),
    ("mela", ("Mele", ""), ("Apples", "")),
    ("Milk", ("Latte", ""), ("Milk", "")),
    ("sliced bread", ("Pane", "sliced"), ("Sliced bread", "")),  # an item of the English catalog only
    ("sliced tomatoes", ("Pomodori", "sliced"), ("Tomatoes", "sliced")),
    ("whole milk", ("Latte", "whole"), ("Milk", "whole")),
    ("Semi-skimmed milk", ("Latte", "Semi-skimmed"), ("Milk", "Semi-skimmed")),
    ("red onions", ("Cipolle", "red"), ("Onions", "red")),
    ("pane a fette", ("Pane", "a fette"), ("Bread", "a fette")),
    ("latte intero", ("Latte", "intero"), ("Milk", "intero")),
    ("cipolla rossa", ("Cipolle", "rossa"), ("Onions", "rossa")),
    ("mozzarella di bufala", ("Mozzarella", "di bufala"), ("Mozzarella", "di bufala")),
    ("olio di oliva", ("Olio d'oliva", ""), ("Olive oil", "")),
    ("pasta integrale", ("Pasta", "integrale"), ("Pasta", "integrale")),
    ("wholemeal pasta", ("Pasta", "wholemeal"), ("Pasta", "wholemeal")),  # the list's own word first
    ("goat cheese", ("Formaggio", "goat"), ("Cheese", "goat")),
    ("acqua frizzante", ("Acqua", "frizzante"), ("Water", "frizzante")),
    ("ice cream", ("Gelato", ""), ("Ice cream", "")),
    # A product the list's language has no item for becomes its main item, qualified.
    ("coconut milk", ("Latte", "coconut"), ("Coconut milk", "")),
    ("latte di cocco", ("Latte", "di cocco"), ("Coconut milk", "")),
    ("soy milk", ("Latte", "soy"), ("Soy Milk", "")),
    # Products of their own: never the item of one of their words.
    ("peanut butter", None, ("Peanut butter", "")),
    ("garlic bread", None, None),
    ("tomato paste", None, None),
    ("apple pie", None, None),
    ("butter beans", None, None),
    ("red wine vinegar", None, None),
    ("succo di limone", None, None),
    # The last word is an item, but the phrase is Italian: its head is the first word, unknown.
    ("vellutata di zucca", None, None),
    ("filetto di salmone", None, None),
    ("tomato sauce", ("Sugo di pomodoro", ""), ("Tomato sauce", "")),
    ("succo di mela", ("Succo di mela", ""), ("Apple juice", "")),
    ("egg noodles", None, None),
    ("brodo di pollo", None, None),
    ("burro di arachidi", None, None),
    ("chicken stock", None, None),
    ("passata di pomodoro", None, None),
    ("carta forno", None, None),
]


@pytest.mark.parametrize(("said", "italian", "english"), SPOKEN)
def test_resolve_spoken_names(said, italian, english):
    for locale, expected in (("it-IT", italian), ("en-GB", english)):
        name, spec, in_catalog = asyncio.run(_bilingual_client(locale).resolve("u1", said))
        assert (name, spec, in_catalog) == ((*expected, True) if expected else (said, "", False)), locale


def test_built_specs_stay_within_the_limit():
    from bring_mcp.bring_client import MAX_SPEC, join_spec

    assert join_spec("sliced", "2") == "sliced, 2" and join_spec("", "2") == "2" and join_spec("sliced", "") == "sliced"
    long = join_spec("q" * 300, "1 kg")
    assert len(long) == MAX_SPEC and long.endswith(", 1 kg")  # the quantity survives, not the qualifier
    assert join_spec("sliced", "y" * 300) == "y" * MAX_SPEC
    assert len(merge_spec("a" * 150, "b" * 150)) == MAX_SPEC
    assert merge_spec("x" * 300, "") == "x" * 300  # a long spec set in the app is left alone


def test_a_stem_shared_by_two_items_designates_neither():
    from bring_mcp.bring_client import _Index

    index = _Index("it", {"fish": "Pesce", "peaches": "Pesche", "apples": "Mele"})
    assert index.get(["pesce"]) == "fish" and index.get(["pesche"]) == "peaches"
    assert index.get(["pesca"]) is None  # one peach, or a misspelt fish?
    assert index.get(["mela"]) == "apples"


def test_catalog_name_never_splits():
    """lookup() finds what to remove with it: "tomato sauce" must not designate the tomatoes."""
    client = _bilingual_client("it-IT")
    assert asyncio.run(client.catalog_name("u1", "sliced bread")) == "sliced bread"
    assert asyncio.run(client.catalog_name("u1", "pomodoro")) == "Pomodori"
    items = [Item("1", "Pomodori", ""), Item("2", "Pane", "")]
    assert asyncio.run(client.lookup("u1", items, "pane a fette")) is None
    assert asyncio.run(client.lookup("u1", items, "tomatoes")).uuid == "1"


def test_item_missing_from_the_list_language_is_not_stored_under_its_key():
    """English has a "Peanut butter" item, Italian doesn't: it must not land as "Erdnussbutter"."""
    client = _bilingual_client("it-IT")
    assert asyncio.run(client.catalog_name("u1", "peanut butter")) == "peanut butter"


def test_language():
    assert asyncio.run(_bilingual_client("it-IT").language("u1")) == "it-IT"
