"""Every page and API route answers against a loaded database (`just up && just reset`)."""

import os

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif("DATABASE_URL" not in os.environ, reason="needs a loaded database: run `just test`")


@pytest.fixture(scope="module")
def client():
    from bugsigdb_app.app import app
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("path, text", [
    ("/", "BugSigDB"),
    ("/search?q=crohn", "Crohn"),
    ("/taxon/239934", "Akkermansia"),
    ("/conditions", "Parkinson"),
    ("/condition/MONDO:0005180", "Parkinson"),
    ("/studies", "/study/"),
    ("/matrix", "Faecalibacterium"),
    ("/matrix?site=saliva&rank=phylum&c=nothing%3B%3B%25&t=2147483648&columns=x", "Nothing here is called"),
    ("/matrix?site=nowhere&t=816", "No study"),
    ("/api/matrix?c=parkinson%27s+disease", "MONDO:0005180"),
    ("/api/taxa/239934", "Akkermansia"),
    ("/api/conditions/MONDO:0005180", "Parkinson"),
    ("/healthz", "true"),
])
def test_page(client, path, text):
    r = client.get(path)
    assert r.status_code == 200
    assert text in r.text


def test_study_experiment_and_signature_pages(client):
    sig = client.get("/api/taxa/239934?signature_limit=1").json()["signatures"][0]
    study = f"/study/{sig['study_id']}"
    experiment = f"{study}/experiment/{sig['experiment_id']}"
    for path in (study, experiment, f"{experiment}/signature/{sig['signature_id']}"):
        assert client.get(path).status_code == 200, path


def test_missing_things_are_404(client):
    for path in ("/taxon/1", "/study/nope", "/condition/EFO:nope", "/api/taxa/1", "/matrix/studies/EFO:nope/816"):
        assert client.get(path).status_code == 404, path
