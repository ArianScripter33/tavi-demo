from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tavi.db.connection import open_connection, transaction
from tavi.domain.errors import TransientProviderError
from tavi.domain.models import ActorContext
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.web.app import create_app
from tavi.whatsapp.client import WhatsAppCloudClient
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.runner import run_whatsapp_inbox
from tavi.whatsapp.service import WhatsAppChannelService
from tavi.whatsapp.webhook import InboundWhatsAppMessage
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.whatsapp

_TEST_PHONE_NUMBER_ID = "109876543210987"
_TEST_APP_KEY = "synthetic-meta-app-key-for-inbox-tests"
_TEST_VERIFY_VALUE = "synthetic-meta-verify-value-for-inbox-tests"
_TEST_ACCESS_VALUE = "synthetic-meta-access-value-for-inbox-tests"


@pytest.fixture(scope="module")
def pg_cluster() -> Iterator[EphemeralPostgres]:
    cluster = start_ephemeral_postgres()
    try:
        yield cluster
    finally:
        cluster.stop_and_cleanup()


@pytest.fixture
def dsn(pg_cluster: EphemeralPostgres) -> str:
    pg_cluster.reset_tables()
    return pg_cluster.dsn


def _sign(raw_body: bytes) -> str:
    digest = hmac.new(_TEST_APP_KEY.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _build_text_webhook(
    *,
    wamid: str,
    sender: str,
    body: str,
    phone_number_id: str = _TEST_PHONE_NUMBER_ID,
) -> bytes:
    payload: dict[str, Any] = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_inbox",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": sender,
                                    "timestamp": "1765301000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _build_audio_webhook(*, wamid: str, sender: str, media_id: str) -> bytes:
    payload: dict[str, Any] = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_inbox",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": _TEST_PHONE_NUMBER_ID},
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": sender,
                                    "timestamp": "1765301010",
                                    "type": "audio",
                                    "audio": {
                                        "id": media_id,
                                        "mime_type": "audio/ogg; codecs=opus",
                                        "voice": True,
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _test_config() -> WhatsAppCloudConfig:
    return WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )


def _link_owner(dsn: str, service: WhatsAppChannelService, *, wa_id: str) -> None:
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
    clients_list = identity.list_shop_clients(actor=owner_actor)
    owner_cid = next(c["client_id"] for c in clients_list if c["client_name"] == "owner-mcp-demo")
    service.link_phone(
        actor=owner_actor,
        person_id="duena-ficticia",
        client_grant_id=str(owner_cid),
        wa_id=wa_id,
    )


def _wait_until(predicate: Any, *, timeout_seconds: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Condition was not satisfied before timeout")


class _SlowChatAgent:
    def __init__(self, delay_seconds: float, reply_text: str) -> None:
        self._delay_seconds = delay_seconds
        self._reply_text = reply_text

    def handle_turn(
        self,
        *,
        actor: ActorContext,
        message: str,
        action: str = "",
        history: list[dict[str, str]] | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        _ = (actor, message, action, history, turn_id)
        time.sleep(self._delay_seconds)
        return {"text": self._reply_text, "tool_traces": ["slow_agent"]}


class _SlowTranscriber:
    def __init__(self, delay_seconds: float, transcript: str) -> None:
        self._delay_seconds = delay_seconds
        self._transcript = transcript

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str | None = None,
    ) -> str | None:
        _ = (audio_bytes, mime_type)
        time.sleep(self._delay_seconds)
        return self._transcript


def test_webhook_returns_under_100ms_while_3s_chat_and_voice_finish_async(dsn: str) -> None:
    """POST /callbacks/whatsapp must return < 100 ms even with 3-second upstream delays."""
    sent_lock = threading.Lock()
    sent: list[dict[str, Any]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v27.0/media_"):
            return httpx.Response(
                200,
                json={
                    "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=slow",
                    "mime_type": "audio/ogg; codecs=opus",
                    "file_size": 64,
                },
            )
        if request.method == "GET" and request.url.host == "lookaside.fbsbx.com":
            return httpx.Response(200, content=b"OggS-slow-audio")
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            with sent_lock:
                sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.async"}]})

    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler))
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=client,
        public_base_url="https://tavi.example.mx",
        chat_agent=_SlowChatAgent(delay_seconds=3.0, reply_text="Listo, revisé tu pedido lento."),
        transcriber=_SlowTranscriber(delay_seconds=3.0, transcript="pendientes"),
    )
    owner_phone = "5215510101010"
    _link_owner(dsn, service, wa_id=owner_phone)
    app = create_app(dsn, public_base_url="https://tavi.example.mx", whatsapp_service=service)

    with TestClient(app) as http_client:
        # Warm up TestClient HTTP pipeline with a lightweight GET.
        assert http_client.get("/ficha").status_code == 200

        raw_text = _build_text_webhook(
            wamid="wamid.slow.text.1",
            sender=owner_phone,
            body="¿Qué pedidos tenemos para mañana?",
        )
        t0 = time.perf_counter()
        resp = http_client.post(
            "/callbacks/whatsapp",
            content=raw_text,
            headers={"X-Hub-Signature-256": _sign(raw_text)},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "processed": 1, "duplicates": 0}
        assert elapsed_ms < 100.0, f"Webhook blocked for {elapsed_ms:.1f} ms"

        # Unrelated route stays responsive while the 3-second chat job runs in background.
        t_other = time.perf_counter()
        other_resp = http_client.get("/ficha")
        assert other_resp.status_code == 200
        assert (time.perf_counter() - t_other) * 1000.0 < 200.0

        # Voice note with 3-second transcription also returns < 100 ms.
        raw_voice = _build_audio_webhook(
            wamid="wamid.slow.voice.1",
            sender=owner_phone,
            media_id="media_slow_1",
        )
        t_v = time.perf_counter()
        resp_v = http_client.post(
            "/callbacks/whatsapp",
            content=raw_voice,
            headers={"X-Hub-Signature-256": _sign(raw_voice)},
        )
        voice_elapsed_ms = (time.perf_counter() - t_v) * 1000.0
        assert resp_v.status_code == 200
        assert resp_v.json() == {"status": "ok", "processed": 1, "duplicates": 0}
        assert voice_elapsed_ms < 100.0, f"Voice webhook blocked for {voice_elapsed_ms:.1f} ms"

        # Wait for both asynchronous replies (text reply + voice preview + voice list reply).
        def _both_delivered() -> bool:
            with sent_lock:
                bodies = [json.dumps(m, ensure_ascii=False) for m in sent]
            return any("revisé tu pedido lento" in b for b in bodies) and any(
                "Escuché" in b for b in bodies
            )

        _wait_until(_both_delivered, timeout_seconds=12.0)


def test_regression_webhook_ingestion_never_calls_dispatch_synchronously(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard: handle_webhook must fail test if it ever calls _dispatch_message."""
    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    client = WhatsAppCloudClient(
        cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"messages": []})),
    )
    service = WhatsAppChannelService(dsn, config=cfg, orders=orders, client=client)

    def _forbid_dispatch(_msg: InboundWhatsAppMessage) -> None:
        raise AssertionError("_dispatch_message must not be called during webhook ingestion")

    monkeypatch.setattr(service, "_dispatch_message", _forbid_dispatch)

    raw = _build_text_webhook(wamid="wamid.reg.1", sender="5215522223333", body="Hola")
    result = service.handle_webhook(raw_body=raw, signature_header=_sign(raw))
    assert result == {"status": "ok", "processed": 1, "duplicates": 0}


def test_inbox_encrypts_phone_number_while_queued_and_scrubs_on_completion(dsn: str) -> None:
    """Zero plaintext phone numbers in PostgreSQL while queued; encrypted_payload NULL after."""
    sent: list[dict[str, Any]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.enc"}]})

    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler)),
    )

    sender_phone = "5215598765432"
    raw = _build_text_webhook(wamid="wamid.enc.1", sender=sender_phone, body="Hola")
    res = service.handle_webhook(raw_body=raw, signature_header=_sign(raw))
    assert res == {"status": "ok", "processed": 1, "duplicates": 0}

    with open_connection(dsn) as conn:
        row = conn.execute(
            "SELECT * FROM whatsapp_webhook_inbox WHERE wamid = %s",
            ("wamid.enc.1",),
        ).fetchone()
    assert row is not None
    assert row["status"] == "pending"
    assert row["encrypted_payload"] is not None
    raw_bytes = bytes(row["encrypted_payload"])
    # Neither plaintext phone number nor message body may appear in any column.
    assert sender_phone.encode("utf-8") not in raw_bytes
    assert b"5598765432" not in raw_bytes
    for col_name, col_val in row.items():
        if col_name != "encrypted_payload" and col_val is not None:
            assert sender_phone not in str(col_val)
            assert "5598765432" not in str(col_val)

    # Process the job -> status='processed' and encrypted_payload scrubbed to NULL.
    assert service.process_pending_inbox() == 1
    assert len(sent) == 1

    with open_connection(dsn) as conn:
        done_row = conn.execute(
            "SELECT status, encrypted_payload, processed_at, locked_until "
            "FROM whatsapp_webhook_inbox WHERE wamid = %s",
            ("wamid.enc.1",),
        ).fetchone()
    assert done_row is not None
    assert done_row["status"] == "processed"
    assert done_row["encrypted_payload"] is None
    assert done_row["locked_until"] is None
    assert done_row["processed_at"] is not None


def test_expired_processing_lease_is_reclaimed_without_duplicate_replies(dsn: str) -> None:
    """A row left in processing with expired locked_until is reclaimed and completed once."""
    sent: list[dict[str, Any]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.reclaim"}]})

    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler)),
    )

    raw = _build_text_webhook(wamid="wamid.lease.1", sender="5215533334444", body="Hola")
    assert service.handle_webhook(raw_body=raw, signature_header=_sign(raw)) == {
        "status": "ok",
        "processed": 1,
        "duplicates": 0,
    }
    # Meta retry of the same wamid is deduplicated before enqueueing.
    assert service.handle_webhook(raw_body=raw, signature_header=_sign(raw)) == {
        "status": "duplicate",
        "processed": 0,
        "duplicates": 1,
    }

    # Simulate a crashed worker that left the row in 'processing' with an expired lease.
    with transaction(dsn) as conn:
        conn.execute(
            """
            UPDATE whatsapp_webhook_inbox
            SET status = 'processing',
                attempts = 1,
                locked_until = NOW() - INTERVAL '30 seconds'
            WHERE wamid = %s
            """,
            ("wamid.lease.1",),
        )

    assert service.process_pending_inbox() == 1
    assert len(sent) == 1
    # Re-running worker does not re-process or duplicate the reply.
    assert service.process_pending_inbox() == 0
    assert len(sent) == 1

    with open_connection(dsn) as conn:
        row = conn.execute(
            "SELECT status, attempts, encrypted_payload "
            "FROM whatsapp_webhook_inbox WHERE wamid = %s",
            ("wamid.lease.1",),
        ).fetchone()
    assert row is not None
    assert row["status"] == "processed"
    assert int(row["attempts"]) == 2
    assert row["encrypted_payload"] is None


def test_per_sender_serialization_and_cross_sender_concurrency(dsn: str) -> None:
    """Same sender_hash runs strictly in order; distinct senders run concurrently."""
    events_lock = threading.Lock()
    events: list[tuple[str, str]] = []
    sender_a_first_started = threading.Event()
    sender_b_finished = threading.Event()
    sender_a = "5215566660001"
    sender_b = "5215566660002"

    class _CoordinatingAgent:
        def handle_turn(
            self,
            *,
            actor: ActorContext,
            message: str,
            action: str = "",
            history: list[dict[str, str]] | None = None,
            turn_id: str | None = None,
        ) -> dict[str, Any]:
            _ = (actor, action, history, turn_id)
            if message == "A-first":
                with events_lock:
                    events.append(("start", "A-first"))
                sender_a_first_started.set()
                # Wait for sender B to finish while A-first is still in flight.
                assert sender_b_finished.wait(timeout=5.0), "Sender B was blocked by Sender A"
                with events_lock:
                    events.append(("end", "A-first"))
                return {"text": "Resp A-first", "tool_traces": []}
            if message == "A-second":
                with events_lock:
                    events.append(("start", "A-second"))
                    events.append(("end", "A-second"))
                return {"text": "Resp A-second", "tool_traces": []}
            if message == "B-only":
                assert sender_a_first_started.wait(timeout=5.0), (
                    "Sender A first message did not start concurrently"
                )
            with events_lock:
                events.append(("start", message))
                events.append(("end", message))
            if message == "B-only":
                sender_b_finished.set()
            return {"text": f"Resp {message}", "tool_traces": []}

    def _wa_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.par"}]})

    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler)),
        chat_agent=_CoordinatingAgent(),
        enable_self_serve_beta=True,
    )

    for wamid, sender, body in (
        ("wamid.ord.a1", sender_a, "A-first"),
        ("wamid.ord.a2", sender_a, "A-second"),
        ("wamid.ord.b1", sender_b, "B-only"),
    ):
        raw = _build_text_webhook(wamid=wamid, sender=sender, body=body)
        assert service.handle_webhook(raw_body=raw, signature_header=_sign(raw))["processed"] == 1

    async def _run_workers() -> None:
        stopping = asyncio.Event()
        wakeup = asyncio.Event()
        wakeup.set()
        task = asyncio.create_task(
            run_whatsapp_inbox(
                service,
                stopping,
                wakeup=wakeup,
                max_concurrency=3,
                poll_interval_seconds=0.05,
            )
        )
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                with open_connection(dsn) as conn:
                    rem = conn.execute(
                        "SELECT COUNT(*) AS c FROM whatsapp_webhook_inbox "
                        "WHERE status IN ('pending', 'processing')"
                    ).fetchone()
                if rem is not None and int(rem["c"]) == 0:
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("Timed out draining concurrent inbox jobs")
        finally:
            stopping.set()
            await task

    asyncio.run(_run_workers())

    # Sender B ran while A-first was active, and A-second started strictly AFTER A-first ended.
    assert events.index(("start", "A-first")) < events.index(("start", "B-only"))
    assert events.index(("end", "B-only")) < events.index(("end", "A-first"))
    assert events.index(("end", "A-first")) < events.index(("start", "A-second"))

    # Conversation turns for sender A in whatsapp_chat_turns are stored in strict order.
    actor_a = service._resolve_linked_actor(sender_a)
    assert actor_a is not None
    with open_connection(dsn) as conn:
        turns = conn.execute(
            """
            SELECT role, content
            FROM whatsapp_chat_turns
            WHERE shop_id = %s
            ORDER BY id ASC
            """,
            (actor_a.shop_id,),
        ).fetchall()
    user_turns = [str(t["content"]) for t in turns if t["role"] == "user"]
    assert user_turns == ["A-first", "A-second"]


def test_transient_failures_schedule_exponential_backoff_and_cap_to_failed(dsn: str) -> None:
    """Transient errors back off with next_attempt_at and transition to failed at cap."""
    outbound_attempts = 0

    def _flaky_wa_handler(request: httpx.Request) -> httpx.Response:
        nonlocal outbound_attempts
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") == "read":
            return httpx.Response(200, json={"success": True})
        outbound_attempts += 1
        if outbound_attempts == 1:
            return httpx.Response(503, json={"error": {"code": 2, "message": "Service down"}})
        return httpx.Response(200, json={"messages": [{"id": "wamid.out.recovered"}]})

    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_flaky_wa_handler)),
        max_inbox_attempts=3,
    )

    # 1. Transient Meta 503 on attempt 1 -> rescheduled pending with backoff, recovers on attempt 2.
    raw_recover = _build_text_webhook(wamid="wamid.retry.ok", sender="5215577770001", body="Hola")
    service.handle_webhook(raw_body=raw_recover, signature_header=_sign(raw_recover))
    assert service.process_one_inbox_job() is True

    with open_connection(dsn) as conn:
        row1 = conn.execute(
            """
            SELECT status, attempts, last_error, encrypted_payload,
                   next_attempt_at > NOW() AS backoff_in_future
            FROM whatsapp_webhook_inbox WHERE wamid = %s
            """,
            ("wamid.retry.ok",),
        ).fetchone()
    assert row1 is not None
    assert row1["status"] == "pending"
    assert int(row1["attempts"]) == 1
    assert row1["last_error"] == "transient:TransientProviderError"
    assert row1["encrypted_payload"] is not None
    assert bool(row1["backoff_in_future"]) is True

    # Not due yet -> worker does not claim prematurely.
    assert service.process_one_inbox_job() is False

    # Make it due -> attempt 2 succeeds and scrubs encrypted_payload.
    with transaction(dsn) as conn:
        conn.execute(
            "UPDATE whatsapp_webhook_inbox SET next_attempt_at = NOW() - INTERVAL '1 second' "
            "WHERE wamid = %s",
            ("wamid.retry.ok",),
        )
    assert service.process_one_inbox_job() is True
    with open_connection(dsn) as conn:
        row2 = conn.execute(
            "SELECT status, attempts, encrypted_payload, last_error "
            "FROM whatsapp_webhook_inbox WHERE wamid = %s",
            ("wamid.retry.ok",),
        ).fetchone()
    assert row2 is not None
    assert row2["status"] == "processed"
    assert int(row2["attempts"]) == 2
    assert row2["encrypted_payload"] is None
    assert row2["last_error"] is None

    # 2. Persistent transient failure exhausts max_inbox_attempts -> status='failed' & scrubbed.
    class _AlwaysFailingAgent:
        def handle_turn(
            self,
            *,
            actor: ActorContext,
            message: str,
            action: str = "",
            history: list[dict[str, str]] | None = None,
            turn_id: str | None = None,
        ) -> dict[str, Any]:
            _ = (actor, message, action, history, turn_id)
            raise TransientProviderError("OpenRouter timeout for 5215577770002")

    failing_service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"messages": []})),
        ),
        chat_agent=_AlwaysFailingAgent(),
        enable_self_serve_beta=True,
        max_inbox_attempts=2,
    )
    raw_fail = _build_text_webhook(
        wamid="wamid.retry.exhaust",
        sender="5215577770002",
        body="Dame el resumen de ventas",
    )
    failing_service.handle_webhook(raw_body=raw_fail, signature_header=_sign(raw_fail))

    assert failing_service.process_one_inbox_job() is True
    with transaction(dsn) as conn:
        conn.execute(
            "UPDATE whatsapp_webhook_inbox SET next_attempt_at = NOW() - INTERVAL '1 second' "
            "WHERE wamid = %s",
            ("wamid.retry.exhaust",),
        )
    assert failing_service.process_one_inbox_job() is True

    with open_connection(dsn) as conn:
        failed_row = conn.execute(
            "SELECT status, attempts, encrypted_payload, last_error, processed_at "
            "FROM whatsapp_webhook_inbox WHERE wamid = %s",
            ("wamid.retry.exhaust",),
        ).fetchone()
    assert failed_row is not None
    assert failed_row["status"] == "failed"
    assert int(failed_row["attempts"]) == 2
    assert failed_row["encrypted_payload"] is None
    assert failed_row["last_error"] == "transient:TransientProviderError"
    assert "5215577770002" not in str(failed_row["last_error"])
    assert failed_row["processed_at"] is not None


def test_in_memory_caches_and_rate_limiter_are_thread_safe(dsn: str) -> None:
    """Concurrent worker threads mutating caches and rate-limiter dicts do not race."""
    cfg = _test_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"messages": []})),
        ),
        max_messages_per_window=10,
    )

    def _hammer(idx: int) -> bool:
        service.register_owner_notify_target(shop_id=f"shop-{idx % 4}", wa_id="5215511110000")
        service.register_helper_notify_target(
            shop_id=f"shop-{idx % 4}",
            person_id=f"helper-{idx % 4}",
            wa_id="5215522220000",
        )
        msg = InboundWhatsAppMessage(
            wamid=f"wamid.thr.{idx}",
            phone_number_id=_TEST_PHONE_NUMBER_ID,
            from_wa_id="5215533330000",
            message_type="text",
            text="hola",
        )
        return service._allow_inbound_rate(msg)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_hammer, range(24)))

    # Exactly max_messages_per_window (10) calls must be allowed under concurrent contention.
    assert sum(1 for allowed in results if allowed) == 10
