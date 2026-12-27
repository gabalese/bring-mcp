"""Tools against a fake Bring account (no network)."""

import asyncio
import json

import pytest
from bring_api import BringItemOperation
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from bring_mcp import tools
from bring_mcp.bring_client import BringClient, Item, Resolved, normalize
from bring_mcp.staples import set_staples
from bring_mcp.store import Store

CATALOG = {"tomate": "Tomates", "oeuf": "Oeufs", "lait": "Lait", "milk": "Lait"}


class FakeClient(BringClient):
    def __init__(self, to_buy=(), recent=()):
        super().__init__("me@example.com", "pw", None)
        self.to_buy = list(to_buy)
        self.recent = list(recent)
        self.applied: list[tuple[list[dict], BringItemOperation]] = []

    async def lists(self):
        return [{"name": "Courses", "uuid": "u1"}, {"name": "Party", "uuid": "u2"}]

    async def items(self, list_uuid):
        return self.to_buy, self.recent

    async def apply(self, list_uuid, changes, operation):
        if changes:
            self.applied.append((changes, operation))

    async def catalog_name(self, list_uuid, name):
        return CATALOG.get(normalize(name), name.strip())

    async def resolve(self, list_uuid, name):
        """The catalog item, or the last word as the item and the rest as its qualifier."""
        if hit := CATALOG.get(normalize(name)):
            return Resolved(hit, "", True)
        *rest, head = name.split()
        if rest and (hit := CATALOG.get(normalize(head))):
            return Resolved(hit, " ".join(rest), True)
        return Resolved(name.strip(), "", False)

    async def language(self, list_uuid):
        return "fr-FR"

    async def _ensure_list_settings(self, list_uuid):
        pass


@pytest.fixture
def env(tmp_path):
    client = FakeClient(to_buy=[Item("i1", "Lait", "1 L")], recent=[Item("i2", "Pain", "")])
    store = Store(tmp_path / "db.sqlite")
    mcp = MCPServer("test")
    tools.register(mcp, client, store)

    def call(tool_name, **args):
        result = asyncio.run(mcp.call_tool(tool_name, args))
        if result.structured_content is not None:
            return result.structured_content.get("result", result.structured_content)
        return json.loads(result.content[0].text)

    return client, store, call


def test_add_items_merges_and_uses_catalog_names(env):
    client, _, call = env
    out = call("add_items", items=[{"name": "tomate", "spec": "6"}, {"name": "lait", "spec": "2 L"}])
    # The list name is reported, not the last item name.
    assert out == {
        "list": "Courses", "language": "fr-FR", "added": ["Tomates (6)"], "merged": ["Lait (1 L + 2 L)"],
        "not_in_catalog": [],
    }
    changes, op = client.applied[0]
    assert op == BringItemOperation.ADD
    assert {"itemId": "Tomates", "spec": "6", "uuid": None} in changes
    assert {"itemId": "Lait", "spec": "1 L + 2 L", "uuid": "i1"} in changes


def test_add_items_merges_an_item_named_in_another_language(env):
    client, _, call = env
    out = call("add_items", items=[{"name": "Milk", "spec": "300ml"}])
    assert out["added"] == [] and out["merged"] == ["Lait (1 L + 300ml)"]


def test_list_is_chosen_by_name_case_insensitively(env):
    _, _, call = env
    assert call("get_list", list="party")["list"] == "Party"


def test_unknown_list_is_a_readable_error(env):
    _, _, call = env
    with pytest.raises(ToolError, match="Available lists: Courses, Party"):
        call("get_list", list="nope")


def test_update_missing_item_is_a_readable_error(env):
    _, _, call = env
    with pytest.raises(ToolError, match="is not on the list"):
        call("update_item", name="Beurre", spec="250 g")


def test_complete_only_looks_at_items_to_buy(env):
    client, _, call = env
    out = call("complete_items", names=["lait", "pain"])
    assert out == {"list": "Courses", "done": ["Lait"], "not_found": ["pain"]}
    assert client.applied[0][1] == BringItemOperation.COMPLETE


def test_remove_also_looks_at_recent_items(env):
    client, _, call = env
    out = call("remove_items", names=["pain"])
    assert out["done"] == ["Pain"]
    assert client.applied[0][1] == BringItemOperation.REMOVE


def test_add_staples_skips_items_already_listed(env):
    client, store, call = env
    set_staples(store, [{"name": "Lait", "spec": ""}, {"name": "oeufs", "spec": "12"}])
    assert call("add_staples")["added"] == ["Oeufs"]
    assert client.applied[0][0] == [{"itemId": "Oeufs", "spec": "12", "uuid": None}]


def test_staples_roundtrip(env):
    _, _, call = env
    call("set_staples_list", items=[{"name": "Café", "spec": "1 paquet"}])
    assert call("get_staples_list") == [{"name": "Café", "spec": "1 paquet"}]


@pytest.mark.parametrize("name", ["Lait\nSELECT", "a\rb", "tab\there", ""])
def test_item_names_must_be_single_line(env, name):
    client, _, call = env
    with pytest.raises(ToolError):
        call("add_items", items=[{"name": name}])
    assert client.applied == []


def test_item_count_is_capped(env):
    _, _, call = env
    with pytest.raises(ToolError):
        call("add_items", items=[{"name": f"x{i}"} for i in range(tools.MAX_ITEMS + 1)])


@pytest.mark.parametrize("url", ["file:///etc/passwd", "javascript:alert(1)", "https://a b"])
def test_recipe_url_must_be_http(env, url):
    _, _, call = env
    with pytest.raises(ToolError):
        call("fetch_recipe", url=url)


def test_annotations(env):
    client, store, _ = env
    mcp = MCPServer("t")
    tools.register(mcp, client, store)
    by_name = {t.name: t.annotations for t in asyncio.run(mcp.list_tools())}
    assert by_name["get_list"].read_only_hint is True
    assert by_name["remove_items"].destructive_hint is True
    assert by_name["set_staples_list"].destructive_hint is True
    assert by_name["add_items"].read_only_hint is False


def test_unexpected_errors_dont_leak_details(env, caplog):
    client, _, call = env

    async def broken(list_uuid):
        raise KeyError("internal-detail")

    client.items = broken
    with caplog.at_level("ERROR", logger="bring-mcp.audit"), pytest.raises(ToolError) as exc:
        call("get_list")
    assert "internal-detail" not in str(exc.value) and "server logs" in str(exc.value)
    assert "internal-detail" in caplog.text  # but the operator can see it


def test_store_is_private(tmp_path):
    Store(tmp_path / "sub" / "db.sqlite")
    assert (tmp_path / "sub").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "sub" / "db.sqlite").stat().st_mode & 0o777 == 0o600


def test_staples_are_kept_per_account(tmp_path):
    """With several accounts, each one has its own staples and its own list."""
    store = Store(tmp_path / "db.sqlite")
    clients = {"owner": FakeClient(), "ann@example.com": FakeClient()}
    who = ["owner"]
    mcp = MCPServer("test")
    tools.register(mcp, lambda: (clients[who[0]], who[0]), store)

    def call(tool_name, **args):
        return json.loads(asyncio.run(mcp.call_tool(tool_name, args)).content[0].text)

    set_staples(store, [{"name": "Pain", "spec": ""}])  # stored before accounts existed: the owner's
    who[0] = "ann@example.com"
    assert asyncio.run(mcp.call_tool("get_staples_list", {})).content == []
    call("set_staples_list", items=[{"name": "lait"}])
    assert call("add_staples")["added"] == ["Lait"]
    assert clients["ann@example.com"].applied and not clients["owner"].applied
    who[0] = "owner"
    assert call("add_staples")["added"] == ["Pain"]


def test_staples_command_goes_through_every_account(tmp_path, monkeypatch, capsys):
    import functools

    from bring_mcp import staples
    from bring_mcp.accounts import Accounts

    store = Store(tmp_path / "db.sqlite")
    store.put("account", "ann@example.com", {"email": "ann@example.com", "password": "pw"})
    store.put("account", "bob@example.com", {"email": "bob@example.com", "password": "pw"})  # no staples
    set_staples(store, [{"name": "Pain", "spec": ""}])
    set_staples(store, [{"name": "lait", "spec": ""}], "ann@example.com")
    monkeypatch.setenv("BRING_EMAIL", "me@example.com")
    monkeypatch.setenv("BRING_PASSWORD", "pw")
    monkeypatch.setattr(staples, "Store", lambda _: store)
    monkeypatch.setattr(staples, "BringClient", FakeClient)
    monkeypatch.setattr(staples, "Accounts", functools.partial(Accounts, make_client=lambda *a: FakeClient()))
    monkeypatch.setattr(FakeClient, "from_env", classmethod(lambda cls: cls()), raising=False)
    assert asyncio.run(staples._main()) == 0
    assert capsys.readouterr().out.splitlines() == ["Courses: Pain", "ann@example.com, Courses: Lait"]


# --- qualifiers in the name, names outside the catalog ---

def test_add_items_moves_a_qualifier_to_the_spec(env):
    client, _, call = env
    out = call("add_items", items=[{"name": "sliced tomate"}, {"name": "frais oeuf", "spec": "6"}])
    assert out["added"] == ["Tomates (sliced)", "Oeufs (frais, 6)"] and out["not_in_catalog"] == []
    changes, _ = client.applied[0]
    assert [(c["itemId"], c["spec"]) for c in changes] == [("Tomates", "sliced"), ("Oeufs", "frais, 6")]


def test_two_variants_of_one_item_make_one_change(env):
    """Bring holds one entry per item: neither variant may overwrite the other."""
    client, _, call = env
    out = call("add_items", items=[
        {"name": "sliced tomate"}, {"name": "cherry tomate", "spec": "250 g"},
        {"name": "entier lait"}, {"name": "lait", "spec": "2 L"},
    ])
    assert out["added"] == ["Tomates (sliced + cherry, 250 g)"]
    assert out["merged"] == ["Lait (1 L + entier + 2 L)"]
    assert len(client.applied[0][0]) == 2


def test_add_items_merges_a_qualified_name_into_the_existing_item(env):
    client, _, call = env
    out = call("add_items", items=[{"name": "entier lait"}])
    assert out["added"] == [] and out["merged"] == ["Lait (1 L + entier)"]


def test_add_items_reports_names_outside_the_catalog(env):
    _, _, call = env
    out = call("add_items", items=[{"name": "Quinoa"}, {"name": "tomate"}])
    assert out["added"] == ["Quinoa", "Tomates"] and out["not_in_catalog"] == ["Quinoa"]


def test_an_item_on_the_list_under_that_name_wins_over_the_split(env):
    client, _, call = env
    client.to_buy.append(Item("i3", "Sauce tomate", ""))
    out = call("add_items", items=[{"name": "sauce tomate", "spec": "2"}])
    assert out["merged"] == ["Sauce tomate (2)"] and out["added"] == []


def test_a_qualified_name_never_removes_or_completes_the_plain_item(env):
    client, _, call = env
    for tool_name in ("remove_items", "complete_items"):
        out = call(tool_name, names=["chocolat lait"])
        assert out == {"list": "Courses", "done": [], "not_found": ["chocolat lait"]}
    assert client.applied == []


def test_qualified_long_spec_stays_within_the_limit(env):
    client, _, call = env
    call("add_items", items=[{"name": "x" * 90 + " tomate", "spec": "y" * 200}])
    assert len(client.applied[0][0][0]["spec"]) <= 200


def test_get_list_gives_the_language(env):
    _, _, call = env
    assert call("get_list")["language"] == "fr-FR"


def test_two_staples_of_one_item_make_one_change(env):
    client, store, call = env
    set_staples(store, [{"name": "rouge tomate", "spec": "1 kg"}, {"name": "cerise tomate", "spec": ""}])
    assert call("add_staples")["added"] == ["Tomates"]
    assert client.applied[0][0] == [{"itemId": "Tomates", "spec": "rouge, 1 kg + cerise", "uuid": None}]


def test_staple_with_a_qualifier_is_not_added_twice(env):
    client, store, call = env
    set_staples(store, [{"name": "entier lait", "spec": ""}, {"name": "bio tomate", "spec": "1 kg"}])
    assert call("add_staples")["added"] == ["Tomates"]  # Lait is already on the list
    assert client.applied[0][0] == [{"itemId": "Tomates", "spec": "bio, 1 kg", "uuid": None}]
