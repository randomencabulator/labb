"""Scratch copies of an app, for labb's app tester: its current build with empty data and none of its
secrets, apart from the app in every way, and gone when they're done with."""

import os
import time

import pytest

from labb_spawner import app as spawner
from labb_spawner import appdata, database

URL = os.getenv("SPAWNER_TEST_DATABASE_URL", "")


def scratch_runs(docker, part=None):
    return [r for r in docker.runs if "labb.scratch" in r["labels"] and (part is None or r["labels"]["labb.scratch.part"] == part)]


@pytest.fixture
def network(monkeypatch):
    monkeypatch.setattr(spawner, "NETWORK", "labb-apps")


def test_a_copy_of_an_app_with_a_server(http, docker, network):
    app = http.post("/apps", json={"owner": "u1", "name": "Board", "starter": "python"}).json()
    http.put(f"/apps/{app['id']}/settings", params={"owner": "u1"}, json={"variables": [
        {"name": "CITY", "secret": False, "value": "Prishtina"}, {"name": "API_KEY", "secret": True, "value": "sk-real"}]})
    appdata.set_labb(app["id"], {"LABB_URL": "http://labb-web:8000", "LABB_API_KEY": "lba_real"})
    made = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"})
    assert made.status_code == 200, made.text
    copy = made.json()
    assert copy["build"] == 1 and copy["upstream"] == f"http://labb-app-{copy['id']}:8080" and copy["api_upstream"] == ""
    assert copy["left_out"] == ["API_KEY", "LABB_URL", "LABB_API_KEY"] and copy["database"] is False
    [server] = scratch_runs(docker, "server")
    # The app's build, with its plain settings only: no secret, no labb key
    assert server["image"] == f"labb-app-{app['id']}:1"
    assert server["environment"] == {"CITY": "Prishtina", "APP_NAME": "Board", "PORT": "8080"}
    # Its own empty data, not the app's
    data = spawner.scratch_folder(copy["id"]) / "data"
    assert server["volumes"] == {str(data.resolve()): {"bind": "/data", "mode": "rw"}} and not any(data.iterdir())
    assert server["cap_drop"] == ["ALL"] and server["read_only"] and server["user"] == "65534:65534"
    [front] = scratch_runs(docker, "front")
    # The app's live page, read-only, and its own server; on the apps' network and no port of the machine
    assert front["environment"] == {"SERVER": f"labb-app-{copy['id']}-server:8080"}
    assert front["volumes"] == {str(spawner.pages.site(app["id"]).resolve()): {"bind": "/srv", "mode": "ro"}}
    assert front["ports"] is None and front["network"] == "labb-apps" and "networking_config" not in front
    # Nothing that lists or puts apps right sees it
    assert [a["id"] for a in http.get("/apps", params={"owner": "u1"}).json()] == [app["id"]]
    assert not any(k.startswith("labb.app") for r in scratch_runs(docker) for k in r["labels"])


def test_the_same_build_keeps_its_copy_and_a_new_one_replaces_it(http, docker, network):
    app = http.post("/apps", json={"owner": "u1", "name": "Board", "starter": "python"}).json()
    first = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    assert http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()["id"] == first["id"]
    assert http.post(f"/apps/{app['id']}/build", params={"owner": "u1"}).json()["ok"]
    second = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    assert second["id"] != first["id"] and second["build"] == 2
    assert not spawner.scratch_folder(first["id"]).exists() and spawner.scratch_containers(first["id"]) == []


def test_a_copy_goes_when_asked_when_old_and_with_its_app(http, docker, network, monkeypatch):
    app = http.post("/apps", json={"owner": "u1", "name": "Board", "starter": "python"}).json()
    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    # Someone else's app: nothing
    assert http.delete(f"/apps/{app['id']}/scratch/{copy['id']}", params={"owner": "u2"}).status_code == 404
    assert spawner.scratch_containers(copy["id"])
    assert http.delete(f"/apps/{app['id']}/scratch/{copy['id']}", params={"owner": "u1"}).status_code == 204
    assert spawner.scratch_containers(copy["id"]) == [] and not spawner.scratch_folder(copy["id"]).exists()
    # Gone already, or not a copy's id: fine either way
    assert http.delete(f"/apps/{app['id']}/scratch/{copy['id']}", params={"owner": "u1"}).status_code == 204
    assert http.delete(f"/apps/{app['id']}/scratch/..%2f..", params={"owner": "u1"}).status_code in (204, 404)

    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    assert spawner.scratch_sweep(time.time()) == []
    assert spawner.scratch_sweep(time.time() + spawner.SCRATCH_MINUTES * 60 + 1) == [copy["id"]]

    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    http.delete(f"/apps/{app['id']}", params={"owner": "u1"})
    assert spawner.scratch_containers(copy["id"]) == [] and not spawner.scratch_folder(copy["id"]).exists()


def test_a_copy_left_without_its_app_is_swept(http, docker, network):
    app = http.post("/apps", json={"owner": "u1", "name": "Board"}).json()
    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    spawner.find(app["id"], "u1").remove(force=True)
    assert spawner.scratch_sweep(time.time()) == [copy["id"]]


def test_only_the_owner_and_only_so_many(http, docker, network, monkeypatch):
    app = http.post("/apps", json={"owner": "u1", "name": "Board"}).json()
    assert http.post(f"/apps/{app['id']}/scratch", params={"owner": "u2"}).status_code == 404
    monkeypatch.setattr(spawner, "SCRATCH_MAX_TOTAL", 1)
    other = http.post("/apps", json={"owner": "u1", "name": "Other"}).json()
    assert http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).status_code == 200
    assert http.post(f"/apps/{other['id']}/scratch", params={"owner": "u1"}).status_code == 503


def test_from_a_checkout_its_on_a_loopback_port(http, docker):
    app = http.post("/apps", json={"owner": "u1", "name": "Board"}).json()
    copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
    [front] = scratch_runs(docker, "front")
    assert front["ports"] == {"8080/tcp": ("127.0.0.1", None)}
    assert copy["upstream"].startswith(f"http://{spawner.UPSTREAM_HOST}:4")


def test_a_copy_that_doesnt_start_leaves_nothing(http, docker, network):
    app = http.post("/apps", json={"owner": "u1", "name": "Board", "starter": "python"}).json()
    docker.crashing[f"labb-app-{app['id']}:1"] = b"Traceback: boom\n"
    made = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"})
    assert made.status_code == 502 and "boom" in made.json()["detail"]
    assert spawner.scratches() == [] and not any(c.labels.get("labb.scratch") for c in docker.running)


def test_a_records_lost_folder_is_still_cleaned_up(docker, network):
    folder = spawner.sources.DATA / "scratch" / "0123456789ab"
    folder.mkdir(parents=True)
    assert spawner.scratch_sweep(time.time()) == ["0123456789ab"] and not folder.exists()


@pytest.mark.skipif(not URL, reason="SPAWNER_TEST_DATABASE_URL isn't set")
def test_a_copy_has_an_empty_database_of_its_own_with_the_apps_migrations(http, docker, network, monkeypatch):
    import psycopg
    monkeypatch.setattr(database, "ADMIN_URL", URL)
    monkeypatch.setattr(database, "_server_ready", False)
    app = http.post("/apps", json={"owner": "u1", "name": "Board", "starter": "python"}).json()
    http.put(f"/apps/{app['id']}/files/db/migrations/0001_items.sql", params={"owner": "u1"},
             json={"content": "CREATE TABLE items (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text);"})
    assert http.post(f"/apps/{app['id']}/database", params={"owner": "u1"}).status_code == 200
    assert http.post(f"/apps/{app['id']}/build", params={"owner": "u1"}).json()["ok"]
    password = appdata.database_password(app["id"])
    with psycopg.connect(psycopg.conninfo.make_conninfo(URL, user=database.name_of(app["id"]), password=password,
                                                        dbname=database.name_of(app["id"])), autocommit=True) as c:
        c.execute("INSERT INTO items (name) VALUES ('real row')")
    assert http.post(f"/apps/{app['id']}/api", params={"owner": "u1"}).status_code == 200
    try:
        copy = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"}).json()
        assert copy["database"] is True and copy["api"] is True and copy["api_upstream"] == f"http://labb-app-{copy['id']}-api:8080"
        [server] = scratch_runs(docker, "server")
        url = server["environment"]["DATABASE_URL"]
        assert database.name_of(copy["id"]) in url and database.name_of(app["id"]) not in url
        # Its migrations ran, on an empty table of its own
        reachable = url.replace(f"@{database.APP_HOST}:{database.APP_PORT}", "@" + URL.split("@", 1)[1].split("/", 1)[0])
        with psycopg.connect(reachable) as c:
            assert c.execute("SELECT count(*) FROM items").fetchone() == (0,)
        [api] = scratch_runs(docker, "api")
        assert database.api_role_of(copy["id"]) in api["environment"]["API_DB_URI"]
        assert api["environment"]["API_JWT_SECRET"] != appdata.api_secrets(app["id"])["jwt_secret"]
        assert http.delete(f"/apps/{app['id']}/scratch/{copy['id']}", params={"owner": "u1"}).status_code == 204
        assert not database.exists(copy["id"])
        # The app's own is as it was
        with psycopg.connect(psycopg.conninfo.make_conninfo(URL, user=database.name_of(app["id"]), password=password,
                                                            dbname=database.name_of(app["id"]))) as c:
            assert c.execute("SELECT name FROM items").fetchall() == [("real row",)]

        # A migration that fails on an empty database says so, and leaves nothing behind
        http.put(f"/apps/{app['id']}/files/db/migrations/0002_bad.sql", params={"owner": "u1"}, json={"content": "SELECT * FROM nope;"})
        appdata.set_api_secrets(app["id"], None)
        failed = http.post(f"/apps/{app['id']}/scratch", params={"owner": "u1"})
        assert failed.status_code == 409 and "0002_bad.sql" in failed.json()["detail"]
        assert spawner.scratches() == []
    finally:
        for record in spawner.scratches():
            spawner.remove_scratch(record["id"])
        database.drop(app["id"])
