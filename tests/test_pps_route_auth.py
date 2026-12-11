"""Route auth + path-confinement tests for the PPS HTTP server.

server_http.py cannot be imported without live services: at import time it
blocks in wait_for_dependencies() and load_tokens() may write a token file.
So route coverage is static (ast) rather than a TestClient run.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
AUTH_PATH = ROOT / "pps" / "auth.py"
SERVER_PATH = ROOT / "pps" / "docker" / "server_http.py"


def _load_auth():
    spec = importlib.util.spec_from_file_location("pps_auth_under_test", AUTH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def auth():
    return _load_auth()


# --------------------------------------------------------------------------
# Static control: every route handler must reach check_auth
# --------------------------------------------------------------------------

# Routes that legitimately do not call check_auth, with the reason.
ROUTE_ALLOWLIST = {
    "health_check": "liveness probe, no entity data",
    "pps_health": "read-only diagnostic (AUTH_EXEMPT_TOOLS)",
    "tech_search": "shared family knowledge, read-only (AUTH_EXEMPT_TOOLS)",
    "tech_list": "shared family knowledge, read-only (AUTH_EXEMPT_TOOLS)",
    # KNOWN GAP, not endorsed: GET with no token support, aggregate counts only.
    # Left unguarded on purpose in this change (outside the brief); remove from
    # this list when it is guarded.
    "friction_stats": "aggregate friction counts only (known gap)",
    "pps_regenerate_token": "master-token-only via validate_master_only",
}

HTTP_VERBS = {"get", "post", "put", "delete", "patch"}


def _is_route(fn: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    for dec in fn.decorator_list:
        if (
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id == "app"
            and dec.func.attr in HTTP_VERBS
        ):
            return True
    return False


def _called_names(fn) -> set[str]:
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
    return names


def unguarded_routes(source: str) -> list[str]:
    """Route handlers that neither call check_auth nor call a helper that does."""
    tree = ast.parse(source)
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))]
    calls = {f.name: _called_names(f) for f in funcs}
    guarded = {name for name, c in calls.items() if "check_auth" in c}
    changed = True
    while changed:  # helpers that delegate to a guarded helper
        changed = False
        for name, c in calls.items():
            if name not in guarded and c & guarded:
                guarded.add(name)
                changed = True
    return sorted(
        f.name for f in funcs
        if _is_route(f) and f.name not in guarded and f.name not in ROUTE_ALLOWLIST
    )


def test_every_route_calls_check_auth():
    missing = unguarded_routes(SERVER_PATH.read_text(encoding="utf-8"))
    assert missing == [], f"routes without check_auth: {missing}"


def test_static_control_detects_an_unguarded_route():
    src = (
        "@app.post('/x')\nasync def naked(request):\n    return 1\n"
        "@app.post('/y')\nasync def ok(request):\n    check_auth(1,2,3,4,5)\n"
    )
    assert unguarded_routes(src) == ["naked"]


@pytest.mark.parametrize("route", [
    "texture_delete", "anchor_delete", "anchor_resync", "crystal_delete",
])
def test_formerly_open_routes_are_guarded(route):
    assert route not in unguarded_routes(SERVER_PATH.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# check_auth: strict / permissive / notice rate limit
# --------------------------------------------------------------------------

def test_strict_rejects_missing_and_wrong(auth, monkeypatch):
    monkeypatch.setattr(auth, "STRICT_AUTH", True)
    assert auth.check_auth("", "ent", "mst", "lyra", "t") is not None
    assert auth.check_auth("nope", "ent", "mst", "lyra", "t") is not None
    assert auth.check_auth("ent", "ent", "mst", "lyra", "t") is None
    assert auth.check_auth("mst", "ent", "mst", "lyra", "t") is None


def test_permissive_allows_and_logs_missing_once(auth, monkeypatch, capsys):
    monkeypatch.setattr(auth, "STRICT_AUTH", False)
    auth._MISSING_CREDENTIAL_COUNTS.clear()
    assert auth.check_auth("", "ent", "mst", "lyra", "toolA") is None
    err = capsys.readouterr().err
    assert "[PPS Auth] NOTICE: no credential for toolA on lyra's PPS (permissive)" in err
    assert "count=1" in err


def test_notice_rate_limit_first_then_every_100th(auth, monkeypatch, capsys):
    monkeypatch.setattr(auth, "STRICT_AUTH", False)
    auth._MISSING_CREDENTIAL_COUNTS.clear()
    for _ in range(250):
        auth.check_auth("", "ent", "mst", "lyra", "toolB")
    lines = [l for l in capsys.readouterr().err.splitlines() if "NOTICE" in l]
    assert len(lines) == 3
    assert "count=1]" in lines[0] and "count=100]" in lines[1] and "count=200]" in lines[2]
    # counters are per tool
    auth.check_auth("", "ent", "mst", "lyra", "toolC")
    assert "toolC" in capsys.readouterr().err


def test_permissive_wrong_token_warns_without_leaking_it(auth, monkeypatch, capsys):
    monkeypatch.setattr(auth, "STRICT_AUTH", False)
    auth._MISSING_CREDENTIAL_COUNTS.clear()
    assert auth.check_auth("secret-wrong-value", "ent", "mst", "lyra", "t") is None
    err = capsys.readouterr().err
    assert "Invalid token" in err and "secret-wrong-value" not in err
    assert "NOTICE" not in err


def test_valid_token_logs_nothing(auth, capsys):
    auth._MISSING_CREDENTIAL_COUNTS.clear()
    assert auth.check_auth("ent", "ent", "mst", "lyra", "t") is None
    assert capsys.readouterr().err == ""


# --------------------------------------------------------------------------
# resolve_word_photo_path
# --------------------------------------------------------------------------

def test_word_photo_accepts_normal_names(auth, tmp_path):
    d = tmp_path / "wp"
    d.mkdir()
    assert auth.resolve_word_photo_path(d, "my_photo") == d.resolve() / "my_photo.md"
    assert auth.resolve_word_photo_path(d, "my_photo.md") == d.resolve() / "my_photo.md"


@pytest.mark.parametrize("bad", [
    "", "..", "../x", "a/../b", "a/b", "/etc/passwd", "a\\b", "x\x00y", "..md", "a..b",
])
def test_word_photo_rejects_bad_names(auth, tmp_path, bad):
    d = tmp_path / "wp"
    d.mkdir()
    with pytest.raises(ValueError):
        auth.resolve_word_photo_path(d, bad)


def test_word_photo_rejects_symlink_pointing_outside(auth, tmp_path):
    d = tmp_path / "wp"
    d.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("x")
    (d / "link.md").symlink_to(outside)
    with pytest.raises(ValueError):
        auth.resolve_word_photo_path(d, "link")


# --------------------------------------------------------------------------
# resolve_tech_ingest_path
# --------------------------------------------------------------------------

@pytest.fixture
def docs_root(tmp_path):
    root = tmp_path / "docs"
    (root / "sub").mkdir(parents=True)
    (root / "a.md").write_text("a")
    (root / "sub" / "b.md").write_text("b")
    (root / ".hidden.md").write_text("h")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("c")
    return root


def test_tech_ingest_accepts_files_inside_root(auth, docs_root):
    assert auth.resolve_tech_ingest_path(str(docs_root / "a.md"), [docs_root]) == (docs_root / "a.md").resolve()
    assert auth.resolve_tech_ingest_path(str(docs_root / "sub" / "b.md"), [docs_root]).name == "b.md"


def test_tech_ingest_rejects_outside_dotfiles_and_traversal(auth, docs_root, tmp_path):
    outside = tmp_path / "other.md"
    outside.write_text("o")
    for bad in [
        str(outside),
        "/etc/passwd",
        str(docs_root / ".hidden.md"),
        str(docs_root / ".git" / "config"),
        str(docs_root / "sub" / ".." / ".." / "other.md"),
        "",
    ]:
        with pytest.raises(ValueError):
            auth.resolve_tech_ingest_path(bad, [docs_root])


def test_tech_ingest_rejects_symlink_escape_and_symlink_to_dotfile(auth, docs_root, tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("s")
    (docs_root / "escape.md").symlink_to(outside)
    (docs_root / "viadot.md").symlink_to(docs_root / ".hidden.md")
    with pytest.raises(ValueError):
        auth.resolve_tech_ingest_path(str(docs_root / "escape.md"), [docs_root])
    with pytest.raises(ValueError):
        auth.resolve_tech_ingest_path(str(docs_root / "viadot.md"), [docs_root])


def test_tech_ingest_rejects_everything_with_no_roots(auth, docs_root):
    with pytest.raises(ValueError):
        auth.resolve_tech_ingest_path(str(docs_root / "a.md"), [])


def test_tech_ingest_roots_env(auth, monkeypatch, tmp_path):
    monkeypatch.delenv("TECH_INGEST_ROOTS", raising=False)
    assert auth.tech_ingest_roots_from_env() == [Path("/app/docs")]
    import os
    monkeypatch.setenv("TECH_INGEST_ROOTS", os.pathsep.join([str(tmp_path), "/x/y"]))
    assert auth.tech_ingest_roots_from_env() == [tmp_path, Path("/x/y")]


# --------------------------------------------------------------------------
# MCP forwarder (pps/server.py): credential on DELETE goes in a header only
# --------------------------------------------------------------------------

DUMMY_CRED = "dummy-cred-for-test"


@pytest.fixture
def forwarder(monkeypatch, tmp_path):
    """Import pps/server.py with ENTITY_PATH pointed at an empty tmp dir."""
    import asyncio
    pytest.importorskip("mcp")
    ent = tmp_path / "lyra"
    ent.mkdir()
    monkeypatch.setenv("ENTITY_PATH", str(ent))
    spec = importlib.util.spec_from_file_location("pps_server_under_test", ROOT / "pps" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ENTITY_TOKEN", DUMMY_CRED)
    tools = asyncio.run(mod.list_tools())  # populates the schema cache _forward reads
    mod._test_tools = tools
    return mod


@pytest.mark.parametrize("tool,arg,value", [
    ("texture_delete", "uuid", "abc-123"),
    ("tech_delete", "doc_id", "some-doc"),
])
def test_forwarder_delete_sends_header_not_url(forwarder, tool, arg, value):
    from unittest import mock
    resp = mock.Mock(ok=True)
    resp.json.return_value = {"success": True}
    with mock.patch.object(forwarder.requests, "delete", return_value=resp) as m:
        forwarder._forward(tool, {arg: value})
    assert m.call_count == 1
    url = m.call_args.args[0]
    assert url.endswith(f"/tools/{tool}/{value}")
    assert DUMMY_CRED not in url and "token" not in url.lower()
    assert m.call_args.kwargs["headers"] == {"X-PPS-Token": DUMMY_CRED}


def test_forwarder_tech_ingest_sends_token_in_body(forwarder):
    from unittest import mock
    resp = mock.Mock(ok=True, status_code=200)
    resp.json.return_value = {"success": True}
    with mock.patch.object(forwarder.requests, "post", return_value=resp) as m:
        forwarder._forward("tech_ingest", {"filepath": "/app/docs/a.md"})
    assert m.call_args.kwargs["json"]["token"] == DUMMY_CRED
    assert DUMMY_CRED not in m.call_args.args[0]


def test_every_tool_except_exempt_has_token_in_schema(forwarder):
    exempt = set(_load_auth().AUTH_EXEMPT_TOOLS)
    lacking = {t.name for t in forwarder._test_tools if "token" not in t.inputSchema.get("properties", {})}
    assert lacking == exempt


def test_tech_write_tools_no_longer_exempt(auth):
    assert "tech_ingest" not in auth.AUTH_EXEMPT_TOOLS
    assert "tech_delete" not in auth.AUTH_EXEMPT_TOOLS
    assert {"tech_search", "tech_list", "pps_health", "pps_regenerate_token"} == set(auth.AUTH_EXEMPT_TOOLS)


def test_delete_routes_take_credential_from_header_only():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in ("texture_delete", "tech_delete"):
            params = [a.arg for a in fn.args.args]
            assert "token" not in params and "x_pps_token" in params
            assert "?token" not in (ast.get_docstring(fn) or "")
