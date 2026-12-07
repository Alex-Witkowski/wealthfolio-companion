"""Scalable's Tagesgeld (``sc overnight``) in a Wealthfolio account of its own - fabricated data."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from brokersync import config as config_mod
from brokersync.adapters import AdapterError
from brokersync.adapters import scalable as sc_mod
from brokersync.adapters.scalable import ScalableAdapter
from brokersync.model import SAVINGS, Kind
from brokersync.sync import Syncer
from brokersync.vault import Vault
from brokersync.wealthfolio import WealthfolioClient

from .fakes import PASSWORD, FakeWealthfolio
from .test_sync import RecordingNotifier


def item(id, when, typ, amount, description="", **kw):
    return {"id": id, "currency": "EUR", "type": "CASH_TRANSACTION", "status": "SETTLED", "is_cancellation": False,
            "last_event_datetime": when, "cash_transaction_type": typ, "amount": amount,
            "description": description, "custodian": None, "related_isin": None, **kw}


# Cash account: a deposit, a transfer to the Tagesgeld and one back. Tagesgeld: both transfers' other sides at the
# same moment (as Scalable lists them), interest and a deposit from outside. Amounts are floats, as sc sends them.
BROKER = [item("sc-t01", "2026-03-01T09:00:00Z", "DEPOSIT", 1000),
          item("sc-t02", "2026-03-05T10:00:00Z", "CASH_TRANSFER_OUT", -400, "Internal Transfer"),
          item("sc-t03", "2026-05-02T08:00:00Z", "CASH_TRANSFER_IN", 50, "Internal Transfer")]
OVERNIGHT = [item("CASH_TEST01", "2026-03-05T10:00:00Z", "CASH_TRANSFER_IN", 400, "Internal Transfer"),
             item("CASH_TEST02", "2026-04-01T00:00:00Z", "INTEREST", 1.25),
             item("CASH_TEST03", "2026-04-10T12:00:00Z", "DEPOSIT", 100, "TEST Überweisung"),
             item("CASH_TEST04", "2026-05-02T08:00:00Z", "CASH_TRANSFER_OUT", -50, "Internal Transfer"),
             item("CASH_TEST05", "2026-05-03T00:00:00Z", "INTEREST", 0.5, status="CONFIRMED")]
RECORDING = {"transactions": [{"items": BROKER, "cursor": None}], "details": {}, "holdings": {"items": []},
             "cash": {"cash_balance": 650.0},
             "overnight_transactions": [{"items": OVERNIGHT[:2], "cursor": "c2"},
                                        {"items": OVERNIGHT[2:], "cursor": None}],
             "overnight": {"balance": 451.25, "interest_rate": 0.02}}


class Recorded(sc_mod._Replay):
    """The replay of a recording, which also notes the commands asked."""

    def __init__(self, recording):
        super().__init__(deepcopy(recording))
        self.calls: list[tuple] = []

    def run(self, *args):
        self.calls.append(args)
        return super().run(*args)


def adapter(recording=RECORDING, *, savings=True, known=()):
    a = ScalableAdapter({}, {})
    a._cli = Recorded(recording)
    a.with_savings = savings
    a.known_ids = set(known)
    return a


def test_without_a_savings_account_the_tagesgeld_is_not_asked():
    a = adapter(savings=False)
    txs = a.get_transactions(None)
    assert {t.id for t in txs} == {"sc-t01", "sc-t02", "sc-t03"}
    assert [c for c in a._cli.calls if c[0] == "overnight"] == []
    assert a.get_cash() == [sc_mod.CashBalance("EUR", D("650.0"))]


def test_the_tagesgeld_is_read_into_its_own_account():
    txs = {t.id: t for t in adapter().get_transactions(None)}
    savings = {k: t for k, t in txs.items() if t.account == SAVINGS}
    # Every page, settled bookings only (the confirmed interest waits), ids with the savings prefix.
    assert set(savings) == {"sav-CASH_TEST01", "sav-CASH_TEST02", "sav-CASH_TEST03", "sav-CASH_TEST04"}
    assert (savings["sav-CASH_TEST02"].kind, savings["sav-CASH_TEST02"].net) == (Kind.INTEREST, D("1.25"))
    assert (savings["sav-CASH_TEST03"].kind, savings["sav-CASH_TEST03"].net) == (Kind.DEPOSIT, D("100"))
    assert all(t.account == "" for k, t in txs.items() if k.startswith("sc-"))


def test_a_transfer_is_linked_from_the_cash_side():
    txs = {t.id: t for t in adapter().get_transactions(None)}
    assert txs["sc-t02"].own_transfer and txs["sc-t02"].kind == Kind.WITHDRAWAL
    assert txs["sav-CASH_TEST01"].pair == "sc-t02"
    assert txs["sc-t03"].own_transfer and txs["sc-t03"].kind == Kind.DEPOSIT
    assert txs["sav-CASH_TEST04"].pair == "sc-t03"
    # A deposit from outside is no transfer, even with a matching amount elsewhere.
    assert not txs["sc-t01"].own_transfer and not txs["sav-CASH_TEST03"].pair


def test_a_side_booked_before_keeps_the_other_a_plain_booking():
    # The cash side was booked as a withdrawal before the Tagesgeld was read: its savings side is a deposit
    # of its own. The savings side booked before: the cash side stays a withdrawal. Never counted twice.
    txs = {t.id: t for t in adapter(known={"sc-t02", "sav-CASH_TEST04"}).get_transactions(None)}
    assert not txs["sav-CASH_TEST01"].pair
    assert not txs["sc-t03"].own_transfer


def test_different_amounts_or_days_apart_are_no_transfer():
    broker = [item("sc-t02", "2026-03-05T10:00:00Z", "CASH_TRANSFER_OUT", -400),
              item("sc-t04", "2026-03-05T10:00:00Z", "CASH_TRANSFER_OUT", -300)]
    overnight = [item("O1", "2026-03-05T10:00:00Z", "CASH_TRANSFER_IN", 399.99),
                 item("O2", "2026-03-15T10:00:00Z", "CASH_TRANSFER_IN", 300)]
    assert sc_mod.own_transfers(broker, overnight) == {}
    # Two equal transfers: each finds its own other side, the nearest in time.
    broker = [item("b1", "2026-03-05T10:00:00Z", "CASH_TRANSFER_OUT", -100),
              item("b2", "2026-03-06T10:00:00Z", "CASH_TRANSFER_OUT", -100)]
    overnight = [item("o2", "2026-03-06T10:00:00Z", "CASH_TRANSFER_IN", 100),
                 item("o1", "2026-03-05T10:00:01Z", "CASH_TRANSFER_IN", 100)]
    assert sc_mod.own_transfers(broker, overnight) == {"b1": "sav-o1", "b2": "sav-o2"}


def test_only_the_days_from_the_savings_start_are_booked():
    from datetime import UTC, datetime

    a = adapter()
    a.savings_since = datetime(2026, 4, 5, tzinfo=UTC)
    txs = {t.id: t for t in a.get_transactions(None)}
    assert {k for k, t in txs.items() if t.account == SAVINGS} == {"sav-CASH_TEST03", "sav-CASH_TEST04"}
    # The transfer whose savings side is before the start is no own transfer: it books as a withdrawal.
    assert not txs["sc-t02"].own_transfer and txs["sc-t03"].own_transfer


def test_a_cancellation_on_the_tagesgeld_is_reported():
    [tx] = sc_mod.savings_transactions([item("X1", "2026-04-02T00:00:00Z", "INTEREST", -1.25, is_cancellation=True)])
    assert (tx.id, tx.kind, tx.raw_type, tx.account) == ("sav-X1", Kind.UNKNOWN, "INTEREST_CANCELLATION", SAVINGS)
    assert "description" not in tx.raw


def test_the_balance_of_the_tagesgeld():
    assert adapter().get_cash() == [sc_mod.CashBalance("EUR", D("650.0")),
                                    sc_mod.CashBalance("EUR", D("451.25"), SAVINGS)]


def test_without_a_tagesgeld_at_scalable_the_error_says_what_to_do():
    class NoTagesgeld(Recorded):
        def run(self, *args):
            if args[0] == "overnight":
                raise sc_mod.ScError("error", "No overnight savings account found")
            return super().run(*args)

    a = adapter()
    a._cli = NoTagesgeld(RECORDING)
    with pytest.raises(AdapterError, match="kein Tagesgeld-Konto wählen"):
        a.get_transactions(None)


def setup(tmp_path, monkeypatch, wf, *, savings=True):
    monkeypatch.setattr(ScalableAdapter, "cli_factory", lambda files: Recorded(RECORDING))
    cfg = config_mod.Config(wealthfolio_url="http://wf", public_url="https://sync:8443")
    cfg.brokers["scalable"] = config_mod.BrokerConfig(enabled=True, cash_account_id="acc-cash",
                                                      portfolio_account_id="acc-depot", start_date="2026-01-01",
                                                      savings_account_id="acc-savings" if savings else "")
    config_mod.save(tmp_path, cfg)
    v = Vault(tmp_path)
    v.update(lambda d: d.__setitem__("wealthfolio_password", PASSWORD))
    v.set_broker_credentials("scalable", {"portfolio_id": ""})
    v.set_broker_session("scalable", {"files": {"session.json": "{}"}})
    syncer = Syncer(tmp_path, wealthfolio=lambda u, p: WealthfolioClient(u, p, transport=wf.transport()),
                    notifier=RecordingNotifier(), adapters={"scalable": ScalableAdapter})
    syncer.recalc_wait = 0
    return syncer


def cash_of(wf, account):
    return sum((wf.CASH_SIGN[a["activityType"]] * D(a["amount"]) for a in wf.activities if a["accountId"] == account),
               D(0))


def test_a_run_books_the_tagesgeld_and_each_transfer_once(tmp_path, monkeypatch):
    wf = FakeWealthfolio()
    syncer = setup(tmp_path, monkeypatch, wf)
    [r] = syncer.run()
    assert r.status == "ok", r.messages
    on_savings = sorted((a["activityType"], a["amount"]) for a in wf.activities if a["accountId"] == "acc-savings")
    assert on_savings == [("DEPOSIT", "100"), ("INTEREST", "1.25"), ("TRANSFER_IN", "400"), ("TRANSFER_OUT", "50")]
    assert cash_of(wf, "acc-savings") == D("451.25") and cash_of(wf, "acc-cash") == D("650")
    # The savings sides are marked with their pair: nothing new next time, nothing missing, balances match.
    [r2] = syncer.run()
    assert (r2.created, r2.failed) == (0, 0)
    assert syncer.state.gaps("scalable") == []
    assert not [d for d in syncer.state.reconcile("scalable")["deviations"] if d["key"].startswith("savings:")]
    assert ("savings", "451.25") in {(b["account"], b["amount"]) for b in syncer.state.balances("scalable")}


def test_transfers_booked_before_the_tagesgeld_was_assigned_get_their_savings_side(tmp_path, monkeypatch):
    wf = FakeWealthfolio()
    [r] = setup(tmp_path, monkeypatch, wf, savings=False).run()
    assert r.status == "ok" and cash_of(wf, "acc-cash") == D("650")
    # Now the user assigns the Tagesgeld: the transfers booked on the cash account before (as withdrawal /
    # deposit) get their savings side on their own - the money is in both accounts once.
    syncer = setup(tmp_path, monkeypatch, wf)
    [r2] = syncer.run()
    assert r2.status == "ok", r2.messages
    assert sorted(a["activityType"] for a in wf.activities if a["accountId"] == "acc-savings") == \
        ["DEPOSIT", "DEPOSIT", "INTEREST", "WITHDRAWAL"]
    assert cash_of(wf, "acc-savings") == D("451.25") and cash_of(wf, "acc-cash") == D("650")
    assert syncer.state.meta("savings-account:scalable") == "acc-savings"
