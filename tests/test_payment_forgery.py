"""Payment paths an outsider could use to get a paid role without paying.

    .venv/bin/python -m pytest tests/test_payment_forgery.py -q
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
mongomock = pytest.importorskip("mongomock")
os.environ.setdefault('SECRET_KEY', 'test-secret')
os.environ.setdefault('JWT_SECRET_KEY', 'test-jwt-secret')
os.environ.setdefault('MONGO_URI', 'mongodb://localhost:27017/test')
os.environ.setdefault('EMAIL_PASSWORD', 'test')

from flask import Flask

import bifrost
from bifrost.internal import internal_bp, payment_routes, utils as internal_utils
from bifrost.models import BifrostDB
from bifrost.utils import rate_limit


class _FakeRedis:
    def __init__(self): self.d = {}
    def incr(self, k): self.d[k] = self.d.get(k, 0) + 1; return self.d[k]
    def expire(self, k, s): pass
    def get(self, k): return self.d.get(k)


@pytest.fixture
def ctx(monkeypatch):
    client = mongomock.MongoClient()
    fake_mongo = SimpleNamespace(cx=client)
    monkeypatch.setattr(payment_routes, "mongo", fake_mongo)
    monkeypatch.setattr(internal_utils, "mongo", fake_mongo)
    monkeypatch.setattr(bifrost, "redis_client", _FakeRedis())
    monkeypatch.setattr(BifrostDB, "_trigger_event_for_user", lambda *a, **k: None)

    app = Flask(__name__)
    app.config.update(DB_NAME='test', TESTING=True)
    app.register_blueprint(internal_bp)
    rate_limit.register(app)

    db = BifrostDB(client, 'test')
    shop = db.register_application("Shop", "https://shop.test/cb")
    other = db.register_application("Other", "https://other.test/cb")
    shop_doc = db.get_app_by_client_id(shop['client_id'])
    user_id = db.create_account({"client_id": shop['client_id'], "email": "u@shop.test"})
    db.link_user_to_app(user_id, shop_doc['_id'])
    return app, db, shop, other, shop_doc, user_id


def _auth(creds):
    import base64
    raw = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def test_forged_gumroad_ping_does_not_complete_a_sale(ctx):
    app, db, _shop, _other, shop_doc, user_id = ctx
    tx_id = db.create_transaction(str(user_id), shop_doc['_id'], 5, "USD", "premium")
    sale = {"resource_name": "sale", "sale_id": "s1", "url_params[transaction_id]": tx_id}
    status = lambda: db.get_transaction(tx_id)['status']  # noqa: E731
    with app.test_client() as c:
        c.post("/internal/payments/webhook/gumroad", data=sale)             # app has no ping secret
        assert status() == "pending"
        db.add_app_api_key(shop_doc['_id'], "GUMROAD_PING_SECRET", "ping-secret")
        c.post("/internal/payments/webhook/gumroad?secret=guess", data=sale)
        assert status() == "pending"
        c.post("/internal/payments/webhook/gumroad?secret=ping-secret", data=sale)
        assert status() == "completed"


def test_an_app_cannot_grant_roles_in_another_app(ctx):
    app, _db, shop, other, _doc, user_id = ctx
    with app.test_client() as c:
        for path in ("/internal/grant-role", "/internal/payments/activate-trial"):
            r = c.post(path, headers=_auth(other),
                       json={"account_id": str(user_id), "target_client_id": shop['client_id']})
            assert r.status_code == 403, (path, r.data)
        r = c.post("/internal/payments/claim", headers=_auth(other),
                   json={"trx_input": "123456", "target_app_id": shop['client_id'],
                         "identity_type": "account_id", "identity_value": str(user_id)})
        assert r.status_code == 403


def test_claim_cannot_take_someone_elses_payment(ctx):
    app, db, shop, _other, _doc, user_id = ctx
    db.db.payment_logs.insert_many([
        {"trx_id": "ABA-0000111222", "status": "unclaimed", "amount": 5, "currency": "USD"},
        {"trx_id": "ABA-0000999222", "status": "unclaimed", "amount": 5, "currency": "USD"},
    ])
    claim = lambda trx: app.test_client().post(  # noqa: E731
        "/internal/payments/claim", headers=_auth(shop),
        json={"trx_input": trx, "target_app_id": shop['client_id'],
              "identity_type": "account_id", "identity_value": str(user_id)})
    for wildcard in (".", ".*", "2", "(.*)222"):  # regex or too short to be specific
        assert claim(wildcard).status_code == 400, wildcard
    assert claim("999222").status_code == 200        # unique suffix of a real payment works
    assert claim("222").status_code == 400           # ambiguous/short suffix doesn't
    for _ in range(12):                              # then suffix guessing is cut off
        r = claim("000000")
    assert r.status_code == 429
