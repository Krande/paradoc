"""`/api/scopes/project:<ref>/...`: every accepted spelling of a project id uses the same storage folder."""

from urllib.parse import quote

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
asyncpg = pytest.importorskip("asyncpg")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.docstore import LocalDocStore  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import create_app  # noqa: E402
from paradoc.serve import db as db_module  # noqa: E402

ME = "11111111-2222-3333-4444-555555555555"
MINE = "abcdef01-0000-4000-8000-00000000000a"
OTHER = "abcdef01-0000-4000-8000-00000000000b"
HEX_SLUG = "ab" * 16
# Slug -> project id. I am a member of every project but OTHER.
SLUGS = {
    "alpha": MINE,
    "beta": OTHER,
    HEX_SLUG: "abcdef01-0000-4000-8000-00000000000c",
    OTHER: "abcdef01-0000-4000-8000-00000000000d",
}


def _driver_uuid(value):
    """Read a uuid argument as asyncpg does: 32 to 36 characters, hex digits and hyphens only."""
    digits = value.replace("-", "")
    if not 32 <= len(value) <= 36 or len(digits) != 32 or set(digits.lower()) - set("0123456789abcdef"):
        raise asyncpg.DataError(f"invalid UUID {value!r}")
    return digits.lower()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "store"


@pytest.fixture
def client(root, monkeypatch):
    memberships = {_driver_uuid(pid) for pid in SLUGS.values() if pid != OTHER}

    async def is_project_member(pool, *, project_id, user_id):
        return _driver_uuid(project_id) in memberships and _driver_uuid(user_id) == _driver_uuid(ME)

    async def project_id_from_slug(pool, slug):
        if "\x00" in slug:
            raise asyncpg.CharacterNotInRepertoireError("invalid byte sequence")
        return SLUGS.get(slug)

    monkeypatch.setattr(db_module, "is_project_member", is_project_member)
    monkeypatch.setattr(db_module, "project_id_from_slug", project_id_from_slug)

    root.mkdir()
    user = auth_module.User(
        id=ME, iss="test", subject=ME, email="", display_name="", groups=frozenset(), is_admin=False
    )
    app = create_app(doc_store=LocalDocStore(root))
    app.dependency_overrides[auth_module.current_user] = lambda: user
    app.state.db_pool = object()
    # An unhandled error is answered with a 500, as by a real server.
    return TestClient(app, raise_server_exceptions=False)


def _put(client, ref, encode=lambda ref: quote(ref, safe="")):
    return client.put(f"/api/scopes/project:{encode(ref)}/docs/doc/bundle/files/a.txt", content=b"a")


def _stored(root):
    return [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]


@pytest.mark.parametrize(
    "ref",
    [
        MINE,
        MINE.upper(),
        MINE.replace("-", ""),
        MINE.replace("-", "").upper(),
        "{" + MINE + "}",
        "urn:uuid:" + MINE,
        f"  {MINE} ",
        "alpha",
    ],
)
def test_every_spelling_uses_the_same_folder(client, root, ref):
    r = _put(client, ref)
    assert r.status_code == 200, r.text
    assert _stored(root) == [f"projects/{MINE}/doc/files/a.txt"]


def test_percent_encoded_id(client, root):
    r = _put(client, MINE, encode=lambda ref: "".join(f"%{b:02x}" for b in ref.encode()))
    assert r.status_code == 200, r.text
    assert _stored(root) == [f"projects/{MINE}/doc/files/a.txt"]


@pytest.mark.parametrize("ref", ["", "  ", "al\x00pha", MINE[:-1] + "\x00"])
def test_malformed_ref_is_a_400(client, root, ref):
    assert _put(client, ref).status_code == 400
    assert _stored(root) == []


@pytest.mark.parametrize(
    "ref",
    [
        # An existing project I am not a member of, by slug and by id.
        "beta",
        OTHER.upper(),
        OTHER.replace("-", ""),
        "{" + OTHER + "}",
        "urn:uuid:" + OTHER,
        # Projects that do not exist.
        "gamma",
        "{abcdef01-0000-4000-8000-0000000000ff}",
        MINE + "0",
    ],
)
def test_refusal_does_not_tell_whether_the_project_exists(client, root, ref):
    r = _put(client, ref)
    assert (r.status_code, r.json()) == (403, {"detail": "forbidden"})
    assert _stored(root) == []


@pytest.mark.parametrize("ref", [HEX_SLUG, OTHER])
def test_id_wins_over_a_slug_that_reads_as_one(client, root, ref):
    """I am a member of the project with this slug, but not of the one with this id (if any)."""
    assert _put(client, ref).status_code == 403
    assert _stored(root) == []
