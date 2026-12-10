from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select, text

from fulcrum.storage.workspace import WorkspaceStore
from fulcrum.workspaces.keys import keys
from fulcrum.workspaces.migration import migrate

from test_workspace_isolation import PROMPT, VERIFIED, member, users, workspace


def _issue(client, home, scopes=None):
    return client.post(home + "/api-keys", headers=VERIFIED, json={
        "name": "Test integration", "scopes": scopes or ["generate"],
    }).raise_for_status().json()


def _auth(secret):
    return {"Authorization": f"Bearer {secret}"}


def test_keys_are_scoped_hashed_rotatable_and_revocable(users):
    app, alice, bob, _ = users
    a, b = workspace(alice, "Alice"), workspace(bob, "Bob")
    home, other = f"/workspaces/{a}", f"/workspaces/{b}"
    result = _issue(alice, home)
    record, secret = result["key"], result["secret"]
    path = f"/api-keys/{record['id']}"
    assert alice.get(home + "/api-keys").json() == [record]
    assert bob.get(other + "/api-keys").json() == []
    assert bob.post(other + path + "/rotate", headers=VERIFIED, json={"version": 1}).status_code == 404
    assert bob.delete(other + path, headers=VERIFIED).status_code == 404
    with WorkspaceStore(app.state.database_engine, a)._transaction() as connection:
        row = connection.execute(select(keys)).one()
        assert row.digest == sha256(secret.encode()).hexdigest()
        assert secret not in str(row)

    generate = "/routing/generate"
    assert alice.post(home + generate, headers=_auth(secret), json={"prompt": PROMPT}).status_code == 200
    assert bob.post(other + generate, headers=_auth(secret), json={"prompt": PROMPT}).status_code == 401
    assert alice.post(home + generate, headers=_auth(secret + "x"), json={"prompt": PROMPT}).status_code == 401
    assert alice.get(home + "/routing/requests", headers=_auth(secret)).status_code == 403
    assert alice.get(home + "/models", headers=_auth(secret)).status_code == 403
    assert alice.get(home + "/api-keys", headers=_auth(secret)).status_code == 403
    assert alice.delete(home + path, headers={**VERIFIED, **_auth(secret)}).status_code == 403

    rotated = alice.post(home + path + "/rotate", headers=VERIFIED, json={"version": 1}).raise_for_status().json()
    assert rotated["key"]["id"] == record["id"] and rotated["key"]["version"] == 2
    assert rotated["secret"] != secret
    assert alice.post(home + path + "/rotate", headers=VERIFIED, json={"version": 1}).status_code == 409
    assert alice.post(home + generate, headers=_auth(secret), json={"prompt": PROMPT}).status_code == 401
    assert alice.post(home + generate, headers=_auth(rotated["secret"]), json={"prompt": PROMPT}).status_code == 200

    for _ in range(2):
        assert alice.delete(home + path, headers=VERIFIED).status_code == 204
    assert alice.post(home + generate, headers=_auth(rotated["secret"]), json={"prompt": PROMPT}).status_code == 401
    assert alice.post(home + path + "/rotate", headers=VERIFIED, json={"version": 2}).status_code == 409
    assert alice.get(home + "/api-keys").json()[0]["revoked_at"] is not None
    with WorkspaceStore(app.state.database_engine, a)._transaction() as connection:
        assert connection.scalar(select(keys.c.digest)) is None


def test_admins_manage_keys_and_scope_limits_read_only_keys(users):
    _, alice, bob, _ = users
    a = workspace(alice, "Alice")
    home = f"/workspaces/{a}"
    member(alice, a, "bob", "member").raise_for_status()
    assert bob.get(home + "/api-keys").status_code == 403
    assert bob.post(home + "/api-keys", headers=VERIFIED, json={"name": "test", "scopes": ["generate"]}).status_code == 403
    member(alice, a, "bob", "admin").raise_for_status()
    assert bob.post(home + "/api-keys", json={"name": "test", "scopes": ["generate"]}).status_code == 403
    assert bob.post(home + "/api-keys", headers=VERIFIED, json={"name": "test", "scopes": ["admin"]}).status_code == 422
    result = _issue(bob, home, ["models:read"])
    auth = _auth(result["secret"])
    assert bob.get(home + "/models", headers=auth).status_code == 200
    assert bob.post(home + "/routing/generate", headers=auth, json={"prompt": PROMPT}).status_code == 403
    assert bob.get(home + "/overview/live", headers=auth).status_code == 403
    assert bob.get(home + "/members", headers=auth).status_code == 403


def test_upgrade_from_workspace_revision_one_preserves_existing_data(users):
    app, alice, _, _ = users
    home = f"/workspaces/{workspace(alice, 'Original')}"
    existing = alice.post(home + "/routing/rule-sets", headers=VERIFIED, json={"rules": []}).raise_for_status().json()
    engine = app.state.database_engine
    with engine.begin() as connection:
        keys.drop(connection)
        connection.execute(text("DELETE FROM fulcrum_schema_revisions WHERE version = 2"))
    migrate(engine)
    migrate(engine)
    assert alice.get(home + "/routing/rule-sets").json() == [existing]
    assert _issue(alice, home)["key"]["version"] == 1
    assert alice.delete(home + f"/api-keys/{uuid4()}", headers=VERIFIED).status_code == 404


def test_sdk_previews_and_diagnostics_require_their_respective_scopes(users):
    _, alice, bob, _ = users
    home = f"/workspaces/{workspace(alice, 'SDK')}"
    other = f"/workspaces/{workspace(bob, 'Other')}"
    generate = _auth(_issue(alice, home)["secret"])
    read = _auth(_issue(alice, home, ["models:read"])["secret"])

    preview = "/routing/preview"
    response = alice.post(home + preview, headers=generate, json={"prompt": PROMPT}).raise_for_status().json()
    assert response["decision"]["selected_model_id"].startswith("mock:")
    assert alice.get(home + "/routing/requests").json()["items"] == []
    assert alice.post(home + preview, headers=read, json={"prompt": PROMPT}).status_code == 403
    assert bob.post(other + preview, headers=generate, json={"prompt": PROMPT}).status_code == 401

    diagnostics = "/routing/provider-health"
    assert alice.get(home + diagnostics, headers=read).raise_for_status().json()[0]["provider"] == "mock"
    assert alice.get(home + diagnostics, headers=generate).status_code == 403
    assert bob.get(other + diagnostics, headers=read).status_code == 401
    assert alice.get(home + "/routing/requests", headers=read).status_code == 403
