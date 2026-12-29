import click
from apscheduler.schedulers import SchedulerNotRunningError
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy.exc import IntegrityError

from shkeeper import requests

from flask import Blueprint, json
# from flask_smorest import Blueprint as SmorestBlueprint
from flask import current_app as app

from shkeeper.modules.classes.crypto import Crypto
from shkeeper.models import *
from shkeeper.services.webhook_hmac import compact_json_bytes, shkeeper_webhook_auth_headers
from datetime import datetime, timedelta

bp = Blueprint("callback", __name__)
# bp_callback = SmorestBlueprint("callback", __name__)

DEFAULT_CURRENCY = 'USD'
CALLBACK_EXECUTOR = ThreadPoolExecutor(max_workers=8)


def is_callback_accepted(response):
    return response.status_code in (200, 202)


def callback_ssl_verify():
    return app.config.get("CALLBACK_VERIFY_SSL", False)


def send_notification_async(tx):
    app_obj = app._get_current_object()
    CALLBACK_EXECUTOR.submit(_send_notification_by_id, app_obj, tx.id)


def send_unconfirmed_notification_async(utx):
    app_obj = app._get_current_object()
    CALLBACK_EXECUTOR.submit(_send_unconfirmed_notification_by_id, app_obj, utx.id)


def _send_notification_by_id(app_obj, tx_id):
    with app_obj.app_context():
        try:
            tx = Transaction.query.get(tx_id)
            if not tx or tx.callback_confirmed or tx.need_more_confirmations:
                return
            send_notification(tx)
        except Exception:
            app_obj.logger.exception(f"Exception while sending async callback for TX id={tx_id}")
        finally:
            db.session.remove()


def _send_unconfirmed_notification_by_id(app_obj, utx_id):
    with app_obj.app_context():
        try:
            utx = UnconfirmedTransaction.query.get(utx_id)
            if not utx or utx.callback_confirmed:
                return
            send_unconfirmed_notification(utx)
        except Exception:
            app_obj.logger.exception(
                f"Exception while sending async callback for UTX id={utx_id}"
            )
        finally:
            db.session.remove()


def send_unconfirmed_notification(utx: UnconfirmedTransaction):
    app.logger.info(
        f"send_unconfirmed_notification started for {utx.crypto} {utx.txid}, {utx.addr}, {utx.amount_crypto}"
    )

    invoice = utx.invoice
    crypto = Crypto.instances[utx.crypto]
    apikey = crypto.wallet.apikey

    notification = {
        "status": "unconfirmed",
        "external_id": invoice.external_id,
        "member_id": invoice.member_id,
        "crypto": utx.crypto,
        "addr": utx.addr,
        "txid": utx.txid,
        "amount": format_decimal(utx.amount_crypto, precision=crypto.precision),
    }

    app.logger.warning(
        f"[{utx.crypto}/{utx.txid}] Posting {notification} to {invoice.callback_url} with api key [REDACTED]"
    )
    body = compact_json_bytes(notification)
    try:
        r = requests.post(
            invoice.callback_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Shkeeper-Api-Key": apikey,
                **shkeeper_webhook_auth_headers(apikey, body),
            },
            timeout=app.config.get("REQUESTS_NOTIFICATION_TIMEOUT"),
            verify=callback_ssl_verify(),
        )
    except Exception as e:
        app.logger.error(
            f"[{utx.crypto}/{utx.txid}] Unconfirmed TX notification failed: {e}"
        )
        return False

    if not is_callback_accepted(r):
        app.logger.warning(
            f"[{utx.crypto}/{utx.txid}] Unconfirmed TX notification failed with HTTP code {r.status_code}"
        )
        return False

    utx.callback_confirmed = True
    db.session.commit()
    app.logger.info(
        f"[{utx.crypto}/{utx.txid}] Unconfirmed TX notification has been accepted"
    )

    return True


def send_notification(tx):
    app.logger.info(f"[{tx.crypto}/{tx.txid}] Notificator started")

    amount_fiat_without_fee = tx.rate.get_orig_amount(tx.amount_fiat)
    transactions = [
        {
            "txid": tx.txid,
            "date": str(tx.created_at),
            "amount_crypto": remove_exponent(tx.amount_crypto),
            "amount_fiat": remove_exponent(tx.amount_fiat),
            "amount_fiat_without_fee": remove_exponent(amount_fiat_without_fee),
            "fee_fiat": remove_exponent(tx.amount_fiat - amount_fiat_without_fee),
            "trigger": True,
            "crypto": tx.crypto,
        }
    ]

    notification = {
        "external_id": tx.invoice.external_id,
        "member_id": tx.invoice.member_id,
        "crypto": tx.invoice.crypto,
        "addr": tx.invoice.addr,
        "fiat": tx.invoice.fiat,
        "balance_fiat": remove_exponent(tx.invoice.balance_fiat),
        "balance_crypto": remove_exponent(tx.invoice.balance_crypto),
        "paid": tx.invoice.status in (InvoiceStatus.PAID, InvoiceStatus.OVERPAID),
        "status": tx.invoice.status.name,
        "transactions": transactions,
        "fee_percent": remove_exponent(tx.invoice.rate.fee),
        "fee_fixed": remove_exponent(tx.invoice.rate.fixed_fee),
        "fee_policy": (
            tx.invoice.rate.fee_policy.name
            if tx.invoice.rate.fee_policy
            else FeeCalculationPolicy.PERCENT_FEE.name
        ),
    }

    overpaid_fiat = tx.invoice.balance_fiat - (
        tx.invoice.amount_fiat * (tx.invoice.wallet.ulimit / 100)
    )
    notification["overpaid_fiat"] = (
        str(round(overpaid_fiat.normalize(), 2)) if overpaid_fiat > 0 else "0.00"
    )

    apikey = Crypto.instances[tx.crypto].wallet.apikey
    app.logger.warning(
        f"[{tx.crypto}/{tx.txid}] Posting {json.dumps(notification)} to {tx.invoice.callback_url} with api key [REDACTED]"
    )
    body = compact_json_bytes(notification)
    try:
        r = requests.post(
            tx.invoice.callback_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Shkeeper-Api-Key": apikey,
                **shkeeper_webhook_auth_headers(apikey, body),
            },
            timeout=app.config.get("REQUESTS_NOTIFICATION_TIMEOUT"),
            verify=callback_ssl_verify(),
        )
    except Exception as e:
        app.logger.error(f"[{tx.crypto}/{tx.txid}] Notification failed: {e}")
        return False

    if not is_callback_accepted(r):
        app.logger.warning(
            f"[{tx.crypto}/{tx.txid}] Notification failed by {tx.invoice.callback_url} with HTTP code {r.status_code}"
        )
        return False

    tx.callback_confirmed = True
    db.session.commit()
    app.logger.info(
        f"[{tx.crypto}/{tx.txid}] Notification has been accepted by {tx.invoice.callback_url}"
    )
    return True


def list_unconfirmed():
    for tx in Transaction.query.filter_by(callback_confirmed=False):
        print(tx)
    else:
        print("No unconfirmed transactions found!")


def send_callbacks():
    for utx in UnconfirmedTransaction.query.filter_by(callback_confirmed=False):
        try:
            send_unconfirmed_notification(utx)
        except Exception as e:
            app.logger.exception(
                f"Exception while sending callback for UTX {utx.crypto}/{utx.txid}"
            )

    for tx in Transaction.query.filter_by(
        callback_confirmed=False, need_more_confirmations=False
    ):
        try:
            delay_until_date = tx.created_at + timedelta(
                seconds=app.config.get("NOTIFICATION_TASK_DELAY")
            )
            if datetime.now() > delay_until_date:
                app.logger.info(
                    f"[{tx.crypto}/{tx.txid}] created at {tx.created_at}, delayed until {delay_until_date}"
                )
                if tx.invoice.status == InvoiceStatus.OUTGOING:
                    tx.callback_confirmed = True
                    db.session.commit()
                else:
                    app.logger.info(f"[{tx.crypto}/{tx.txid}] Notification is pending")
                    send_notification(tx)
            else:
                app.logger.info(
                    f"[{tx.crypto}/{tx.txid}] delaying notification created at {tx.created_at} until {delay_until_date}"
                )
        except Exception as e:
            app.logger.exception(
                f"Exception while sending callback for TX {tx.crypto}/{tx.txid}"
            )

def poll_unconfirmed_payouts():
    app.logger.info("poll_unconfirmed_payouts start")
    cutoff = datetime.utcnow() - timedelta(days=1)
    payouts = (
        Payout.query
        .filter(
            Payout.status == PayoutStatus.IN_PROGRESS,
            (Payout.created_at >= cutoff) | (Payout.error == "Awaiting TRON receipt")
        )
        .all()
    )
    app.logger.info(f"poll_unconfirmed_payouts finished {payouts}")
    for payout in payouts:
        app.logger.info(f"poll_unconfirmed_payouts payout {payout}")
        crypto = Crypto.instances.get(payout.crypto)
        if not crypto:
            continue
        all_confirmed = False
        tx_to_notify = None
        for tx in payout.transactions:
            if not tx or not getattr(tx, "txid", None):
                app.logger.warning(f"Skipping invalid transaction {tx}")
                continue
            try:
                app.logger.info(f"poll_unconfirmed_payouts get_confirmations_by_txid {tx.txid}")
                confirmations = crypto.get_confirmations_by_txid(tx.txid)
                app.logger.info(f"poll_unconfirmed_payouts confirmations {confirmations}")
            except Exception:
                continue
            if confirmations > int(app.config.get("MIN_CONFIRMATION_BLOCK_FOR_PAYOUT")):
                all_confirmed = True
                if not tx_to_notify:
                    tx_to_notify = tx
        if all_confirmed:
            app.logger.info(f"poll_unconfirmed_payouts all_confirmed {payout}")
            app.logger.info(f"poll_unconfirmed_payouts tx_to_notify {tx_to_notify}")
            payout.status = PayoutStatus.SUCCESS
            if payout.error == "Awaiting TRON receipt":
                payout.error = None
            payout.success = "Yes"
            if payout.callback_url and tx_to_notify and app.config.get("ENABLE_PAYOUT_CALLBACK"):
                app.logger.info(f"Notification create {tx_to_notify}")
                notification = Notification(
                    txid=tx_to_notify.txid,
                    object_id=payout.id,
                    type='Payout',
                    crypto=payout.crypto,
                    amount_crypto=payout.amount,
                    callback_url=payout.callback_url,
                )
                db.session.add(notification)
    db.session.commit()

def queue_failed_payout_notifications():
    if not app.config.get("ENABLE_PAYOUT_CALLBACK"):
        return
    payouts = Payout.query.filter(
        Payout.status == PayoutStatus.FAIL,
        Payout.callback_url.isnot(None),
        Payout.callback_url != "",
        ~db.session.query(Notification.id).filter(
            Notification.type == "Payout",
            Notification.object_id == Payout.id,
        ).exists(),
    ).all()
    for payout in payouts:
        # The unique (type, object_id) constraint also protects concurrent scans.
        try:
            with db.session.begin_nested():
                db.session.add(Notification(
                    type="Payout",
                    object_id=payout.id,
                    crypto=payout.crypto,
                    amount_crypto=payout.amount,
                    callback_url=payout.callback_url,
                ))
        except IntegrityError:
            continue
    db.session.commit()


def send_payout_callback_notifier():
    if not app.config.get("ENABLE_PAYOUT_CALLBACK"):
        return
    queue_failed_payout_notifications()
    max_retries = app.config.get("REQUESTS_NOTIFICATION_RETRIES", 10)
    now = datetime.utcnow()
    notifs = Notification.query.filter(
        Notification.retries < max_retries,
        Notification.callback_confirmed == False,
        Notification.type == "Payout",
    ).all()
    for notif in notifs:
        retries = notif.retries or 0
        delay_total = sum((i + 1) ** 2 for i in range(retries + 1))
        next_try_time = notif.created_at + timedelta(seconds=delay_total)
        if now < next_try_time:
            continue
        try:
            app.logger.info(f"[PAYOUT {notif.object_id}] Sending payout callback try={retries}")
            success = send_payout_notification(notif)
            if not success:
                notif.retries = retries + 1
                db.session.commit()
                app.logger.info(
                    f"[PAYOUT {notif.object_id}] Retry #{retries+1}. "
                    f"Next in {(retries+2)**2} sec"
                )
        except Exception:
            notif.retries = retries + 1
            db.session.commit()
            app.logger.exception(f"Exception while sending payout callback object_id={notif.object_id}")

def send_payout_notification(notif: Notification):
    if notif.callback_confirmed:
        return True
    payout = Payout.query.get(notif.object_id)
    if not payout:
        notif.message = "Payout not found"
        db.session.commit()
        return False

    if payout.status not in (PayoutStatus.SUCCESS, PayoutStatus.FAIL):
        return False
    failed = payout.status == PayoutStatus.FAIL
    tx = payout.transactions[0] if payout.transactions else None
    tx_hash = tx.txid if tx else None
    if not tx_hash and not failed:
        app.logger.info(f"[PAYOUT {payout.id}] No tx_hash yet — skipping callback")
        return False
    # A rate-provider outage must not prevent reporting a failed withdrawal.
    amount_fiat = None
    if not failed:
        rate = ExchangeRate.get(DEFAULT_CURRENCY, payout.crypto).get_rate()
        amount_fiat = str(payout.amount * rate)
    payload = {
        "payout_id": payout.id,
        "external_id": payout.external_id,
        "tx_hash": tx_hash,
        "status": "FAIL" if failed else "SUCCESS",
        "amount": str(payout.amount),
        "crypto": payout.crypto,
        "amount_fiat": amount_fiat,
        "currency_fiat": DEFAULT_CURRENCY,
        "timestamp": payout.created_at.isoformat(),
    }
    if failed:
        payload["error"] = payout.error

    crypto = Crypto.instances.get(payout.crypto)
    apikey = crypto.wallet.apikey if crypto and crypto.wallet else ""

    retries = getattr(notif, "retries", 0)
    wait = (retries + 1) ** 2
    app.logger.info(f"[PAYOUT {payout.id}] Sending webhook try={retries}, wait={wait}s")

    body = compact_json_bytes(payload)
    headers = {"Content-Type": "application/json"}
    if apikey:
        headers.update(shkeeper_webhook_auth_headers(apikey, body))
    try:
        r = requests.post(
            payout.callback_url,
            data=body,
            headers=headers,
            timeout=app.config.get("REQUESTS_NOTIFICATION_TIMEOUT", 10),
            verify=callback_ssl_verify(),
        )
    except Exception as e:
        notif.message = str(e)
        db.session.commit()
        return False

    if not is_callback_accepted(r):
        notif.message = f"{r.status_code} {r.reason}"
        db.session.commit()
        return False

    # Success
    notif.callback_confirmed = True
    db.session.commit()
    app.logger.info(f"[PAYOUT {payout.id}] Webhook delivered successfully")
    return True

def poll_all_pending_payouts():
    cutoff = datetime.utcnow() - timedelta(days=1)
    app.logger.info(f"poll_all_pending_payout start")
    pending_payouts = (
        Payout.query
        .filter(
            Payout.task_id.isnot(None),
            Payout.status == PayoutStatus.IN_PROGRESS,
            (Payout.created_at >= cutoff) | (Payout.error == "Awaiting TRON receipt")
        )
        .all()
    )
    app.logger.info(f"poll_all_pending_payout pending_payouts {pending_payouts}")
    for payout in pending_payouts:
        app.logger.info(f"poll_all_pending_payout payout {payout}")
        crypto = Crypto.instances.get(payout.crypto)
        if not crypto:
            continue
        try:
            task_response = crypto.get_task(payout.task_id)
        except Exception:
            app.logger.exception("Cannot read payout task %s", payout.task_id)
            continue
        status = task_response.get("status")
        if status == "RECONCILING":
            payout.error = "Awaiting TRON receipt"
            db.session.commit()
            continue
        app.logger.info(f"poll_all_pending_payout task_response {task_response}")
        if status in ("SUCCESS", "ERROR", "FAILED", "FAILURE"):
            app.logger.info(f"update_from_task")
            app.logger.info(f"update_from_task {task_response}")
            app.logger.info(f"update_from_task {payout.task_id}")
            Payout.update_from_task(task_response, payout.task_id)
    db.session.commit()

def update_confirmations():
    for tx in Transaction.query.filter_by(
        callback_confirmed=False, need_more_confirmations=True
    ):
        try:
            app.logger.info(f"[{tx.crypto}/{tx.txid}] Updating confirmations")
            if not tx.is_more_confirmations_needed():
                app.logger.info(f"[{tx.crypto}/{tx.txid}] Got enough confirmations")
            else:
                app.logger.info(f"[{tx.crypto}/{tx.txid}] Not enough confirmations yet")
        except Exception as e:
            app.logger.exception(
                f"Exception while updating tx confirmations for {tx.crypto}/{tx.txid}"
            )


@bp.cli.command()
def list():
    """Shows list of transaction notifications to be sent"""
    list_unconfirmed()


@bp.cli.command()
def send():
    """Send transaction notification"""
    send_callbacks()


@bp.cli.command()
def update():
    """Update number of confirmation"""
    update_confirmations()


@bp.cli.command()
@click.option("-c", "--confirmations", default=1)
def add(confirmations):
    import time

    crypto = Crypto.instances["BTC"]
    invoice = Invoice.add(
        crypto,
        {
            "external_id": str(time.time()),
            "fiat": "USD",
            "amount": 1000,
            "callback_url": "http://localhost:5000/api/v1/wp_callback",
        },
    )
    tx = Transaction.add(
        crypto,
        {
            "txid": invoice.id * 100,
            "addr": invoice.addr,
            "amount": invoice.amount_crypto,
            "confirmations": confirmations,
        },
    )
