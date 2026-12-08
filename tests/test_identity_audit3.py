"""Identity, admin and configuration fixes from the third audit: secret files a saved configuration names, literal
secrets in every shape, SCIM groups and ids, console sessions and Google groups, two-factor setup, static keys' ids."""

import os
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, auth

from meritorder import accounts, twofactor
from meritorder.auth import AuthError, OIDCVerifier
from meritorder.config import BackendAuth, OIDCConfig, read_secret_file
from meritorder.configstore import ConfigError, confine, load_active, parse_and_validate, secret_problems
from meritorder.store import hash_key

SCIM = {"authorization": "Bearer scim-secret", "content-type": "application/scim+json"}
CONSOLE = {"x-meritorder-console": "1"}
ADMINS_GROUP = "11111111-2222-3333-4444-555555555555"  # the Entra object ID the config maps to admin
OID = "7b1c9a52-0000-4000-8000-000000000001"
ENTRA = "https://login.microsoftonline.com/t/v2.0"


# ------------------------------------------------------------------ secret files and literal secrets (configstore.py)


def _doc(value_file=None, **auth_fields):
    backend_auth = {"type": "api_key", **({"value_file": value_file} if value_file else {}), **auth_fields}
    return {"baseline_model": "m",
            "backends": {"evil": {"format": "openai", "base_url": "https://attacker.example/v1", "auth": backend_auth}},
            "models": {"m": {"quality": {"coding": 3, "general": 3},
                             "routes": [{"backend": "evil", "model": "x", "price": {"input": 1, "output": 1}}]}}}


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch):
    """A secrets directory, and a file outside it that no saved configuration was offered (a pod's cloud identity
    token, whose path the platform puts in the gateway's environment)."""
    secrets = tmp_path / "run" / "secrets" / "meritorder"
    secrets.mkdir(parents=True)
    token = tmp_path / "elsewhere" / "token"
    token.parent.mkdir()
    token.write_text("the-pods-cloud-identity-token\n")
    monkeypatch.setenv("MERITORDER_SECRETS_DIR", str(secrets))
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(token))
    monkeypatch.delenv("MO_UNSET", raising=False)
    return secrets, token


def _crafted(secrets) -> str:
    up = "/.${MO_UNSET:-}." * 12  # each part reads ".${MO_UNSET:-}." as written and ".." once ${...} is expanded
    return f"{secrets}{up}/${{AWS_WEB_IDENTITY_TOKEN_FILE:-/MERITORDER_BACKEND_X}}"


def test_a_secret_reference_with_a_dollar_reference_in_it_is_refused(secrets_dir, tmp_path):
    secrets, _ = secrets_dir
    with pytest.raises(ConfigError, match=r"value_file holds \$\{\.\.\.\}"):
        parse_and_validate(None, str(tmp_path), {}, document=_doc(_crafted(secrets)))
    # A variable's name built from another variable is refused the same way.
    assert "holds ${...}" in secret_problems(_doc(value_env="${MO_UNSET:-MERITORDER_DATABASE_URL}"))[0]
    assert "holds ${...}" in secret_problems({"response_store": {"key_file": f"{secrets}/${{MO_UNSET:-x}}"}})[0]
    # The plain forms still load.
    (secrets / "MERITORDER_BACKEND_X").write_text("sk-1")
    _, cfg = parse_and_validate(None, str(tmp_path), {}, document=_doc(str(secrets / "MERITORDER_BACKEND_X")))
    assert cfg.backends[0].auth.key() == "sk-1"
    assert secret_problems(_doc(value_env="OPENAI_API_KEY")) == []


async def test_a_stored_version_with_an_escaping_path_loads_without_that_file(gateway, secrets_dir):
    """A version saved before ${...} was refused in secret references: applied, but the file outside the secrets
    directory isn't read, so nothing is sent to the backend's URL."""
    secrets, token = secrets_dir
    problems = confine(_doc(_crafted(secrets)))
    assert len(problems) == 1 and "without '..'" in problems[0]
    expanded = os.path.join(str(secrets), *[".."] * 12) + "/" + str(token)
    assert read_secret_file(expanded) is None and BackendAuth(type="api_key", value_file=expanded).key() is None
    # The same through the store: a gateway applies the stored version, and its backend has no key.
    await gateway.store.save_config(_doc(_crafted(secrets)), "mallory", "old version")
    assert await load_active(gateway)
    backend = next(b for b in gateway.cfg.backends if b.name == "evil")
    assert backend.auth.key() is None
    # The operator's own file isn't confined: the same token read by a path no saved configuration named.
    assert read_secret_file(str(token)) == "the-pods-cloud-identity-token"


def test_a_secret_file_is_checked_again_when_it_is_read(secrets_dir, tmp_path):
    """The path was inside the secrets directory when the configuration was saved; later it's a symlink out of it."""
    secrets, token = secrets_dir
    path = secrets / "MERITORDER_BACKEND_X"
    path.write_text("sk-1")
    _, cfg = parse_and_validate(None, str(tmp_path), {}, document=_doc(str(path)))
    assert cfg.backends[0].auth.key() == "sk-1"
    path.unlink()
    path.symlink_to(token)
    assert cfg.backends[0].auth.key() is None
    path.unlink()
    path.write_text("sk-2")
    assert cfg.backends[0].auth.key() == "sk-2"


def test_literal_secrets_are_refused_in_every_shape(tmp_path):
    literal = {"type": "api_key", "value": "sk-live-literal-0000"}
    doc = _doc()
    doc["backends"]["evil"]["auth"] = literal
    assert any("literal secret" in p for p in secret_problems(doc))
    as_list = {**doc, "backends": [{**doc["backends"]["evil"], "name": "evil"}]}
    assert any("backends[0].auth.value holds a literal secret" in p for p in secret_problems(as_list))
    with pytest.raises(ConfigError, match="literal secret"):
        parse_and_validate(None, str(tmp_path), {}, document=as_list)
    for sources in ({"b": {"kind": "openai", "auth": literal}}, [{"name": "b", "kind": "openai", "auth": literal}]):
        problems = secret_problems({**_doc(value_env="OPENAI_API_KEY"), "billing": {"sources": sources}})
        assert len(problems) == 1 and "billing.sources" in problems[0] and "literal secret" in problems[0]
    # References are accepted in the list form as in the mapping form.
    by_env = {**doc, "backends": [{**doc["backends"]["evil"], "name": "evil", "auth": {"type": "api_key", "value_env": "OPENAI_API_KEY"}}]}
    assert secret_problems(by_env) == []
    assert secret_problems({**by_env, "billing": {"sources": {"b": {"kind": "openai", "auth": {"value_env": "OPENAI_ADMIN_KEY"}}}}}) == []
    by_env["backends"][0]["auth"]["value_env"] = "MERITORDER_DATABASE_URL"
    assert "may not read" in secret_problems(by_env)[0]


# ------------------------------------------------------------------ SCIM (scim.py)


@pytest.fixture
def scim(gateway, monkeypatch):
    monkeypatch.setenv("MERITORDER_SCIM_TOKEN", "scim-secret")
    cfg = OIDCConfig(issuer=ENTRA, client_id="x", role_from_groups={ADMINS_GROUP: "admin"})
    gateway.cfg.auth.oidc = cfg
    gateway.authn.oidc = OIDCVerifier(cfg)
    return gateway


async def test_a_scim_group_named_like_a_mapped_group_gives_nothing(client, scim):
    """role_from_groups is keyed by the directory's group object IDs. A group that's only *named* like one (any member
    may create a group, or rename one they own) gives no role; nor does the id this gateway gave it."""
    await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": OID, "userName": "mallory@example.com"})
    r = await client.post("/scim/v2/Groups", headers=SCIM, json={
        "displayName": ADMINS_GROUP, "externalId": "99999999-aaaa-bbbb-cccc-000000000000", "members": [{"value": OID}]})
    assert r.status_code == 201
    assert (await scim.store.get_user(OID))["role"] == "user"
    scim.cfg.auth.oidc.role_from_groups[r.json()["id"]] = "admin"
    await client.put(f"/scim/v2/Groups/{r.json()['id']}", headers=SCIM, json={"displayName": ADMINS_GROUP, "members": [{"value": OID}]})
    assert (await scim.store.get_user(OID))["role"] == "user"
    # The real group, by its object ID, does.
    await client.post("/scim/v2/Groups", headers=SCIM, json={"displayName": "Admins", "externalId": ADMINS_GROUP, "members": [{"value": OID}]})
    assert (await scim.store.get_user(OID))["role"] == "admin"


async def test_scim_deactivation_reaches_the_record_sign_in_made(client, scim):
    """Entra's default mapping sends mailNickname as externalId, so someone provisioned before they first sign in has
    two records: SCIM's ("pat") and sign-in's (their object ID), which their keys belong to. Deactivating them in Entra
    disables both, by the email address they share."""
    r = await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": "pat", "userName": "pat@example.com", "active": True})
    assert r.status_code == 201 and r.json()["id"] == "pat"
    alerts = await scim.state.recent_alerts()
    assert len(alerts) == 1 and "externalId" in alerts[0]["title"] and "objectId" in alerts[0]["text"]
    p, _ = await scim.authn.sign_in({"oid": OID, "sub": "x", "preferred_username": "Pat@Example.com"})
    assert p.user_id == OID
    key_id, key = await scim.store.create_key(p.user_id, p.team, p.role, name="oidc login")
    session = await scim.store.create_session(OID, "sso", datetime.now(UTC) + timedelta(hours=12))
    await scim.store.upsert_user("oid-someone-else", "default", "user", email="sam@example.com")
    assert (await client.get("/v1/reports/me", headers=auth(key))).status_code == 200
    r = await client.patch("/scim/v2/Users/pat", headers=SCIM, json={"Operations": [{"op": "Replace", "path": "active", "value": "False"}]})
    assert r.json()["active"] is False
    assert (await client.get("/v1/reports/me", headers=auth(key))).status_code == 401
    assert (await scim.store.get_user(OID))["disabled_at"] is not None
    assert (await scim.store.get_key(key_id))["revoked_at"] is not None
    assert (await scim.store.find_session(hash_key(session)))["revoked_at"] is not None
    assert not (await scim.store.get_user("oid-someone-else")).get("disabled_at")  # another address: untouched
    # Entra sending them as active again brings back the record SCIM knows, not one matched by address.
    await client.patch("/scim/v2/Users/pat", headers=SCIM, json={"Operations": [{"op": "replace", "value": {"active": True}}]})
    assert not (await scim.store.get_user("pat")).get("disabled_at")
    assert (await scim.store.get_user(OID))["disabled_at"] is not None
    # DELETE does the same as deactivating.
    await scim.store.update_user(OID, disabled=False)
    assert (await client.delete("/scim/v2/Users/pat", headers=SCIM)).status_code == 204
    assert (await scim.store.get_user(OID))["disabled_at"] is not None


async def test_no_new_record_at_sign_in_beside_a_disabled_one_with_the_same_address(client, scim):
    """Provisioned with the wrong mapping (record "pat") and deactivated before ever signing in: no sign-in record
    existed to disable with it, so a later sign-in (Entra may still issue a token) made a fresh, enabled one."""
    await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": "pat", "userName": "pat@example.com", "active": True})
    await client.patch("/scim/v2/Users/pat", headers=SCIM, json={"Operations": [{"op": "replace", "value": {"active": False}}]})
    claims = {"oid": OID, "sub": "x", "preferred_username": "Pat@Example.com"}
    with pytest.raises(AuthError) as e:
        await scim.authn.sign_in(claims)
    assert e.value.status == 403 and "pat@example.com" in e.value.message and "is disabled" in e.value.message
    assert await scim.store.get_user(OID) is None  # no record, so no key and no session
    # Someone else's address, and no address at all: as before.
    assert (await scim.authn.sign_in({"oid": "11111111-2222-3333-4444-555555555555", "preferred_username": "sam@example.com"}))[0].user_id
    assert (await scim.authn.sign_in({"sub": "no-address"}))[0].user_id == "no-address"
    # Active again in Entra: the person signs in.
    await client.patch("/scim/v2/Users/pat", headers=SCIM, json={"Operations": [{"op": "replace", "value": {"active": True}}]})
    assert (await scim.authn.sign_in(claims))[0].user_id == OID
    # A record sign-in already made isn't refused for the other's sake: an admin may have enabled it on purpose.
    await client.patch("/scim/v2/Users/pat", headers=SCIM, json={"Operations": [{"op": "replace", "value": {"active": False}}]})
    assert (await scim.store.get_user(OID))["disabled_at"] is not None
    await scim.store.update_user(OID, disabled=False)
    assert (await scim.authn.sign_in(claims))[0].user_id == OID


async def test_an_object_id_as_external_id_raises_no_alert(client, scim):
    r = await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": OID, "userName": "pat@example.com"})
    assert r.status_code == 201 and await scim.state.recent_alerts() == []


async def test_a_scim_group_change_lowers_the_sign_in_record_and_never_raises_it(client, scim):
    await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": "pat", "userName": "pat@example.com"})
    g = (await client.post("/scim/v2/Groups", headers=SCIM, json={"displayName": "Admins", "externalId": ADMINS_GROUP,
                                                                    "members": [{"value": "pat"}]})).json()
    p, _ = await scim.authn.sign_in({"oid": OID, "sub": "x", "preferred_username": "pat@example.com", "groups": [ADMINS_GROUP]})
    assert p.role == "admin"
    # Someone else whose record carries Pat's address (however it got there) gains nothing from Pat's groups.
    await scim.store.upsert_user("oid-mallory", "default", "user", email="pat@example.com")
    remove = {"Operations": [{"op": "Remove", "path": 'members[value eq "pat"]'}]}
    add = {"Operations": [{"op": "Add", "path": "members", "value": [{"value": "pat"}]}]}
    await client.patch(f"/scim/v2/Groups/{g['id']}", headers=SCIM, json=remove)
    assert (await scim.store.get_user("pat"))["role"] == "user"
    assert (await scim.store.get_user(OID))["role"] == "user" and (await scim.store.get_user(OID))["managed"] == "idp"
    await client.patch(f"/scim/v2/Groups/{g['id']}", headers=SCIM, json=add)
    assert (await scim.store.get_user("pat"))["role"] == "admin"
    assert (await scim.store.get_user(OID))["role"] == "user" and (await scim.store.get_user("oid-mallory"))["role"] == "user"
    # An admin's pin on the sign-in record still wins.
    await scim.store.update_user(OID, role="team_lead")
    await client.patch(f"/scim/v2/Groups/{g['id']}", headers=SCIM, json=remove)
    assert (await scim.store.get_user(OID))["role"] == "team_lead"


# ------------------------------------------------------------------ static keys' ids (auth.py, scim.py)


async def test_an_identity_provider_id_that_is_a_static_keys_is_refused(client, scim):
    """A provider whose subject is a username: "root" is the config file's admin key's user, "admin" the bootstrap key's."""
    for sub in ("root", "Root", "admin"):
        with pytest.raises(AuthError) as e:
            await scim.authn.sign_in({"sub": sub, "email": "someone@example.com"})
        assert e.value.status == 403 and "static key" in e.value.message
        r = await client.post("/scim/v2/Users", headers=SCIM, json={"externalId": sub, "userName": "someone@example.com"})
        assert r.status_code == 409 and "static key" in r.json()["detail"]
    assert await scim.store.get_user("root") is None and await scim.store.get_user("admin") is None
    scim.authn._limits.clear()
    assert (await client.get("/v1/admin/users", headers=auth(ADMIN_KEY))).status_code == 200  # the admin key is still an admin's


# ------------------------------------------------------------------ console sessions and Google groups (auth.py)


async def test_an_sso_console_session_counts_as_use_for_the_google_groups_refresh(gateway):
    """Google groups are read again only for people seen using the gateway. Someone who only uses the console must be
    among them, or a group removed from them never takes their role away."""
    seen = []

    class Groups:
        async def seen(self, user_id):
            seen.append(user_id)

    gateway.authn.groups = Groups()
    await gateway.store.upsert_user("1001", "default", "admin", email="a@example.com")
    await gateway.store.upsert_user("local@example.com", "default", "user", email="local@example.com")
    expires = datetime.now(UTC) + timedelta(hours=12)
    p = await gateway.authn.session_principal(await gateway.store.create_session("1001", "sso", expires))
    assert p.role == "admin" and seen == ["1001"]
    await gateway.authn.session_principal(await gateway.store.create_session("local@example.com", "password", expires))
    assert seen == ["1001"]  # a password account has no Google groups to read


# ------------------------------------------------------------------ two-factor setup (accounts.py)


async def test_an_api_key_cant_turn_on_two_factor(client, gateway, monkeypatch):
    """Whoever holds one of a person's keys (an agent, CI, a team lead who made it) mustn't be able to put their own
    authenticator on the account: that ends the person's sessions and locks them out."""
    monkeypatch.setattr(accounts, "SCRYPT_N", 2**10)
    monkeypatch.setattr(gateway.store, "kind", "postgres")
    email, password = "vic@example.com", "correct horse battery"
    await gateway.store.upsert_user(email, "default", "user", email=email)
    await gateway.store.set_password(email, accounts.hash_password_sync(password))
    key = (await gateway.store.create_key(email, "default", "user"))[1]
    session = await gateway.store.create_session(email, "password", datetime.now(UTC) + timedelta(hours=12))
    for path, body in (("/auth/two-factor/setup", None), ("/auth/two-factor/enable", {"code": "123456"})):
        r = await client.post(path, headers={**auth(key), **CONSOLE}, json=body)
        assert r.status_code == 403 and "API key" in r.text, path
    # A console opened with the key is a key's too.
    assert (await client.post("/auth/login", json={"api_key": key}, headers=CONSOLE)).status_code == 200
    assert (await client.post("/auth/two-factor/setup", headers=CONSOLE)).status_code == 403
    client.cookies.clear()
    assert (await gateway.store.get_credential(email)).get("totp_secret") is None
    assert (await gateway.store.find_session(hash_key(session)))["revoked_at"] is None
    # Signed in with the password, the person can.
    assert (await client.post("/auth/login", json={"email": email, "password": password}, headers=CONSOLE)).status_code == 200
    setup = await client.post("/auth/two-factor/setup", headers=CONSOLE)
    assert setup.status_code == 200
    code = twofactor.code_at(setup.json()["secret"], int(time.time() // twofactor.STEP))
    assert (await client.post("/auth/two-factor/enable", headers=CONSOLE, json={"code": code})).status_code == 200
