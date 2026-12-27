"""Thin async wrapper around bring-api: one logged-in session, lists by name.

bring-api keeps the catalog translations and the list locales private, so a few
helpers below reach into its name-mangled attributes. bring-api is pinned in
pyproject.toml for that reason; the tests cover these helpers.
"""

import asyncio
import json
import os
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import NamedTuple, TypeVar

import aiohttp
from bring_api import Bring, BringItemOperation
from bring_api.const import BRING_DEFAULT_LOCALE
from bring_api.exceptions import BringAuthException

T = TypeVar("T")

# Bring closes a connection idle for about a minute; aiohttp would drop it after 15 s. Kept just
# under Bring's limit, the calls of one conversation skip the TCP and TLS handshake (about 0.2 s).
KEEPALIVE_SECONDS = 50


@dataclass
class Item:
    uuid: str
    name: str
    spec: str


class Resolved(NamedTuple):
    """What a spoken name designates on a list."""

    name: str  # catalog spelling in the list's language, or the name as given
    spec: str  # words split off the name ("sliced bread" -> "Bread", "sliced")
    in_catalog: bool


class BringClient:
    def __init__(self, email: str, password: str, default_list: str | None):
        self.email = email
        self.password = password
        self.default_list = default_list or None
        self._bring: Bring | None = None
        self._session: aiohttp.ClientSession | None = None
        self._local: dict[str, tuple[dict[str, str], _Index]] = {}
        self._settings_checked: set[str] = set()
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "BringClient":
        email, password = os.environ.get("BRING_EMAIL"), os.environ.get("BRING_PASSWORD")
        if not email or not password:
            raise SystemExit("BRING_EMAIL and BRING_PASSWORD must be set")
        return cls(email, password, os.environ.get("BRING_DEFAULT_LIST"))

    async def bring(self) -> Bring:
        async with self._lock:
            if self._bring is None:
                session = aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(keepalive_timeout=KEEPALIVE_SECONDS),
                    timeout=aiohttp.ClientTimeout(total=30),
                )
                bring = Bring(session, self.email, self.password)
                try:
                    await bring.login()  # also loads list settings and catalog translations
                except BaseException:
                    await session.close()
                    raise
                self._bring, self._session = bring, session
            return self._bring

    async def close(self) -> None:
        async with self._lock:
            if self._session is not None:
                await self._session.close()
            self._bring = self._session = None
            self._local.clear()
            self._settings_checked.clear()

    async def _call(self, op: Callable[[Bring], Awaitable[T]]) -> T:
        """Run `op`; if Bring rejects an existing session (refresh token expired), log in again once.

        A failed *login* is not retried: wrong credentials would otherwise double the login
        attempts on every tool call, which could get the Bring account rate-limited."""
        bring = await self.bring()
        try:
            return await op(bring)
        except BringAuthException:
            await self.close()
            return await op(await self.bring())

    async def lists(self) -> list[dict[str, str]]:
        response = await self._call(lambda b: b.load_lists())
        return [{"name": lst.name, "uuid": lst.listUuid} for lst in response.lists]

    async def resolve_list(self, name_or_uuid: str | None) -> tuple[str, str]:
        """Return (uuid, name) for a list name or uuid; default list if None."""
        lists = await self.lists()
        if not lists:
            raise ValueError("This Bring! account has no shopping list")
        wanted = name_or_uuid or self.default_list
        if not wanted:
            await self._ensure_list_settings(lists[0]["uuid"])
            return lists[0]["uuid"], lists[0]["name"]
        for lst in lists:
            if wanted == lst["uuid"] or lst["name"].casefold() == wanted.casefold():
                await self._ensure_list_settings(lst["uuid"])
                return lst["uuid"], lst["name"]
        raise ValueError(f"Unknown list: {wanted}. Available lists: {', '.join(lst['name'] for lst in lists)}")

    async def _ensure_list_settings(self, list_uuid: str) -> None:
        """bring-api reads list settings once, at login. A list created since then has none, so
        its items would be translated with the account language instead of the list's. Reload
        the settings and translations the first time such a list is used."""
        if list_uuid in self._settings_checked:
            return
        bring = await self.bring()
        if list_uuid not in bring.user_list_settings:
            await self._call(lambda b: b.reload_user_list_settings())
            await self._call(lambda b: b.reload_article_translations())
            self._local.clear()
        self._settings_checked.add(list_uuid)

    async def items(self, list_uuid: str) -> tuple[list[Item], list[Item]]:
        """(to buy, recently bought). Names are in the list's language."""
        data = (await self._call(lambda b: b.get_list(list_uuid))).items

        def to_item(p) -> Item:
            return Item(p.uuid, p.itemId, p.specification)

        return [to_item(p) for p in data.purchase], [to_item(p) for p in data.recently]

    async def apply(self, list_uuid: str, changes: list[dict], operation: BringItemOperation) -> None:
        if changes:
            await self._call(lambda b: b.batch_update_list(list_uuid, changes, operation))

    async def parse_recipe(self, list_uuid: str, url: str) -> dict:
        recipe = await self._call(lambda b: b.parse_recipe(url))
        bring = await self.bring()
        ingredients = recipe.items or recipe.ingredients
        return {
            "name": recipe.name or recipe.title,
            "servings": recipe.baseQuantity,
            "ingredients": [
                {"name": self._to_list_language(bring, list_uuid, i.itemId), "spec": i.spec or "", "pantry": i.stock}
                for i in ingredients
            ],
        }

    async def language(self, list_uuid: str) -> str:
        """Locale of the list's items, e.g. "it-IT"."""
        return (await self.bring())._Bring__locale(list_uuid)

    async def catalog_name(self, list_uuid: str, name: str) -> str:
        """Catalog spelling of `name` in the list's language ("œuf" -> "Oeufs", "pomodoro" ->
        "Pomodori"), so Bring files it under the right section with its icon. A catalog name
        in another language is translated ("Milk" -> "Lait" on a French list); unknown names
        pass through."""
        bring = await self.bring()
        return self._match(bring, list_uuid, _words(name)) or name.strip()

    async def resolve(self, list_uuid: str, name: str) -> Resolved:
        """For adding: the catalog item `name` designates, with its qualifiers as a spec.

        "whole milk" is Milk + "whole", "pane a fette" is Pane + "a fette": the catalog item must
        be the head of the phrase (its last words in English, its first in Italian). A phrase whose
        other words name a catalog item too ("egg noodles", "brodo di pollo") is a product of its
        own and stays as given. Never used to find what to remove or complete."""
        bring = await self.bring()
        tokens = name.split()
        if hit := self._match(bring, list_uuid, _words(name)):
            return Resolved(hit, "", True)
        for lang in self._languages(bring, list_uuid):
            if (lang not in HEAD_LAST and lang not in HEAD_FIRST) or lang not in _shipped_catalogs():
                continue
            for n in range(len(tokens) - 1, 0, -1):
                head, rest = (tokens[-n:], tokens[:-n]) if lang in HEAD_LAST else (tokens[:n], tokens[n:])
                head_words = _words(" ".join(head))
                hit = self._match_in(bring, list_uuid, lang, head_words)
                if _shipped_catalogs()[lang].get(head_words):
                    # A word of the phrase's language that the list's language has too ("wholemeal pasta"
                    # on an Italian list) is the list's item of that name, not its translation.
                    names, local = self._local_index(bring, list_uuid)
                    hit = names.get(local.exact.get(_join(head_words, ""), "")) or hit
                if not hit:
                    continue
                rest_words = _words(" ".join(rest))
                if self._names_an_item(bring, list_uuid, rest_words):
                    return Resolved(name.strip(), "", False)
                return Resolved(hit, " ".join(rest), True)
        return Resolved(name.strip(), "", False)

    async def lookup(self, list_uuid: str, items: list[Item], name: str) -> Item | None:
        """The item of `items` that `name` designates, by name or by catalog entry."""
        return find(items, name) or find(items, await self.catalog_name(list_uuid, name))

    def _languages(self, bring: Bring, list_uuid: str) -> list[str]:
        """Languages a name is tried in: the list's, the account's (the app's), English, then the others."""
        first = [bring._Bring__locale(list_uuid)[:2], (getattr(bring, "user_locale", "") or "")[:2], "en"]
        return list(dict.fromkeys([lang for lang in first if lang] + sorted(_shipped_catalogs())))

    def _local_index(self, bring: Bring, list_uuid: str) -> tuple[dict[str, str], "_Index"]:
        """(catalog key -> name, index of those names) for the list's language."""
        locale = bring._Bring__locale(list_uuid)
        if locale not in self._local:
            translations: dict[str, dict[str, str]] = bring._Bring__translations
            if locale in translations:
                names = dict(translations[locale])
            elif locale == BRING_DEFAULT_LOCALE:
                # Bring's catalog keys are Swiss German, so bring-api loads no table for de-CH lists.
                names = {key: key for key in _bundled_catalog_keys()}
            else:
                names = {}
            self._local[locale] = names, _Index(locale[:2], names)
        return self._local[locale]

    def _match_in(self, bring: Bring, list_uuid: str, lang: str, words: list[str]) -> str | None:
        """Name, in the list's language, of the catalog item called `words` in `lang`."""
        names, local = self._local_index(bring, list_uuid)
        if lang == bring._Bring__locale(list_uuid)[:2] and (key := local.get(words)):
            return names[key]
        shipped = _shipped_catalogs().get(lang)
        key = shipped.get(words) if shipped else None
        return names.get(key) if key else None  # only items the list's language has a name for

    def _match(self, bring: Bring, list_uuid: str, words: list[str]) -> str | None:
        if not words:
            return None
        for lang in self._languages(bring, list_uuid):
            if hit := self._match_in(bring, list_uuid, lang, words):
                return hit
        return None

    def _names_an_item(self, bring: Bring, list_uuid: str, words: list[str]) -> bool:
        """Whether `words`, or one of them, is a catalog item in some language."""
        indexes = [self._local_index(bring, list_uuid)[1], *_shipped_catalogs().values()]
        candidates = [words] + [[w] for w in words if len(w) > 2]
        return any(index.get(c) for index in indexes for c in candidates)

    @staticmethod
    def _to_list_language(bring: Bring, list_uuid: str, item_id: str) -> str:
        # The recipe parser returns catalog keys (Swiss German).
        try:
            return bring._Bring__translate(item_id, to_locale=bring._Bring__locale(list_uuid))
        except Exception:
            return item_id


def _bundled_catalog_keys() -> list[str]:
    """Catalog item ids, from the translation table bring-api ships for de-CH."""
    path = resources.files("bring_api") / "locales" / f"articles.{BRING_DEFAULT_LOCALE}.json"
    try:
        return list(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return []


HEAD_LAST = {"en", "de", "nl", "sv", "nb"}  # "sliced bread": the item is the last word
HEAD_FIRST = {"it", "fr", "es", "pt"}  # "pane a fette": the item is the first word


class _Index:
    """Catalog names of one language, found by exact (normalized) name, then by stem."""

    def __init__(self, lang: str, names: dict[str, str] | None = None):
        self.lang = lang
        self.exact: dict[str, str] = {}
        self.stems: dict[str, str | None] = {}  # None: two items share the stem, so it designates neither
        for key, name in (names or {}).items():
            self.add(name, key)

    def add(self, name: str, key: str) -> None:
        words = _words(name)
        self.exact.setdefault(_join(words, ""), key)
        stem = _join(words, self.lang)
        self.stems[stem] = key if self.stems.get(stem, key) == key else None

    def get(self, words: list[str]) -> str | None:
        """Catalog key of the item named `words`."""
        return self.exact.get(_join(words, "")) or self.stems.get(_join(words, self.lang))


@cache
def _shipped_catalogs() -> dict[str, _Index]:
    """language ("it", "en"...) -> index of the catalog names bring-api ships for it.

    Used for names given in another language than the list's. The catalog keys themselves
    (Swiss German) count as German names."""
    folder = resources.files("bring_api") / "locales"
    files = sorted(f for f in folder.iterdir() if f.name.startswith("articles.") and f.name.endswith(".json"))
    indexes: dict[str, _Index] = {}
    for f in files:
        try:
            table = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        index = indexes.setdefault(f.name.split(".")[1][:2], _Index(f.name.split(".")[1][:2]))
        german = indexes.setdefault("de", _Index("de"))
        for key, value in table.items():
            index.add(value, key)
            german.add(key, key)
    return indexes


def _words(name: str) -> list[str]:
    name = name.casefold().replace("œ", "oe").replace("æ", "ae")
    name = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", name)


def _stem(word: str, lang: str) -> str:
    """Singular and plural of a word give the same stem. `lang` "" is the rule of `normalize`."""
    if lang == "it":
        if word == "d":  # "olio d'oliva" / "olio di oliva"
            return "di"
        if len(word) > 3 and word[-1] in "aeio":  # pomodoro / pomodori, mela / mele
            word = word[:-1]
            if word.endswith(("ch", "gh")):  # pesca / pesche
                word = word[:-1]
        return word
    if len(word) <= 3:
        return word
    if lang == "en":
        if word.endswith("ies"):  # berry / berries
            return word[:-3] + "y"
        if word.endswith(("oes", "ses", "xes", "zes", "ches", "shes")):  # tomato / tomatoes
            return word[:-2]
        return word[:-1] if word.endswith("s") and not word.endswith("ss") else word
    return word[:-1] if word[-1] in "sx" else word


def _join(words: list[str], lang: str) -> str:
    return " ".join(_stem(w, lang) for w in words)


def normalize(name: str) -> str:
    """Loose key for matching names: no case, accents, ligatures or plural s/x."""
    return _join(_words(name), "")


def find(items: list[Item], name: str) -> Item | None:
    key = normalize(name)
    return next((i for i in items if normalize(i.name) == key), None)


MAX_SPEC = 200  # what the tools accept as a spec; a spec we build stays within it


def join_spec(qualifier: str, spec: str, limit: int = MAX_SPEC) -> str:
    """Spec of an item whose name carried a qualifier: "sliced" + "2" -> "sliced, 2".

    When both don't fit, the qualifier gives way: the spec is what the user asked for."""
    spec = spec.strip()[:limit]
    room = limit - len(spec) - 2 if spec else limit
    qualifier = qualifier.strip()[: max(room, 0)].strip()
    return ", ".join(part for part in (qualifier, spec) if part)


def merge_spec(old: str, new: str) -> str:
    old, new = old.strip(), new.strip()
    if not old or old.casefold() == new.casefold():
        return new or old
    if not new:
        return old
    return f"{old} + {new}"[:MAX_SPEC].strip()
