"""Тесты API интеграции: приём реплик клиентов и выдача ответов мастеров.

Сценарий вайбер-бота целиком: клиент пишет → заявка заводится сама → мастер
отвечает в приложении → ответ забирается из очереди и подтверждается.
Плюс то, чего быть не должно: сервисных уведомлений в внешнем канале.

Запуск: python -m pytest tests/test_integration.py -v
"""

import uuid
from datetime import datetime

import pytest
from conftest import make_instance

TOKEN = "integration-token-for-tests"


@pytest.fixture()
def itoken(db_path):
    """Ставит обязательный токен интеграции в settings тестовой БД."""
    from api.db import transaction
    from api.integration import TOKEN_SETTING

    with transaction() as connection:
        connection.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (TOKEN_SETTING, TOKEN),
        )
    return {"X-Integration-Token": TOKEN}


def post_message(client, token=None, **fields):
    """Реплика клиента из внешнего мессенджера."""
    payload = {"peer": "viber-peer-1", "text": "Не могу пригнать машину", **fields}
    headers = {"X-Integration-Token": token} if token else {}
    return client.post("/v1/integration/messages", json=payload, headers=headers)


def sync_events(client, headers, cursor=0):
    """События мастера без ожидания: wait=0 — обычный опрос."""
    response = client.get(f"/v1/sync?cursor={cursor}&wait=0", headers=headers)
    assert response.status_code == 200
    return response.json()["events"]


# ==================== Авторизация ====================


def test_token_is_required_when_configured(client, itoken):
    response = post_message(client)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_wrong_token_is_rejected(client, itoken):
    response = post_message(client, token="wrong")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_api_is_open_when_token_not_configured(client):
    """Пустой settings.integration_token — режим локальной сети."""
    response = post_message(client)
    assert response.status_code == 200
    assert response.json()["created"] is True


def test_correct_token_is_accepted(client, itoken):
    response = post_message(client, token=TOKEN)
    assert response.status_code == 200
    assert response.json()["ticket"]["peer"] == "viber-peer-1"


# ==================== Входящие сообщения и заявки ====================


def test_first_message_creates_ticket_for_all_workshops(client, itoken):
    """Заявка создаётся автоматически и уходит во все цеха (workshop_id = NULL)."""
    body = post_message(client, token=TOKEN).json()

    assert body["created"] is True
    assert body["duplicate"] is False
    ticket = body["ticket"]
    assert ticket["status"] == "new"
    assert ticket["workshop_id"] is None
    assert ticket["channel"] == "viber"
    assert ticket["subject"] == "Не могу пригнать машину"
    assert body["message"]["sender"] == "client"
    assert body["message"]["text"] == "Не могу пригнать машину"


def test_ticket_created_event_reaches_master_of_any_workshop(client, headers, itoken):
    """Мастер из цеха узнаёт о заявке чужого цеха: пока все заявки — всем."""
    from api import auth
    from api.db import reading

    with reading() as connection:
        workshop = connection.execute("SELECT id FROM workshops LIMIT 1").fetchone()
    if workshop is None:
        pytest.skip("В базе нет цехов")

    other = make_instance()
    auth.register(other, "Пётр Цеховой", workshop["id"])

    post_message(client, token=TOKEN)

    events = sync_events(client, headers)
    assert [e["type"] for e in events].count("ticket.created") == 1
    assert [e["type"] for e in events].count("message.created") == 1

    other_events = sync_events(client, {auth.HEADER_NAME: other})
    assert "ticket.created" in [e["type"] for e in other_events]


def test_second_message_goes_to_open_ticket(client, itoken):
    first = post_message(client, token=TOKEN).json()
    second = post_message(client, token=TOKEN, text="Ещё раз").json()

    assert second["created"] is False
    assert second["ticket"]["id"] == first["ticket"]["id"]
    assert second["message"]["seq"] == 2


def test_duplicate_msg_id_does_not_duplicate_message(client, itoken):
    msg_id = str(uuid.uuid4())
    first = post_message(client, token=TOKEN, msg_id=msg_id).json()
    again = post_message(client, token=TOKEN, msg_id=msg_id).json()

    assert again["duplicate"] is True
    assert again["message"]["id"] == first["message"]["id"]

    history = client.get(
        f"/v1/tickets/{first['ticket']['id']}/messages",
        headers=_master_headers(),
    )
    assert len(history.json()["messages"]) == 1


def test_closed_ticket_gets_new_ticket_on_next_message(client, headers, itoken):
    first = post_message(client, token=TOKEN).json()
    client.post(
        f"/v1/tickets/{first['ticket']['id']}/accept", headers=headers
    )
    client.post(
        f"/v1/tickets/{first['ticket']['id']}/close",
        json={"reason": "готово"},
        headers=headers,
    )

    second = post_message(client, token=TOKEN, text="Новая проблема").json()
    assert second["created"] is True
    assert second["ticket"]["id"] != first["ticket"]["id"]


def test_empty_message_is_rejected(client, itoken):
    response = post_message(client, token=TOKEN, text="   ")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_bad_channel_is_rejected(client, itoken):
    response = post_message(client, token=TOKEN, channel="Viber!")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


# ==================== Явное создание заявки ====================


def test_explicit_ticket_creation_is_idempotent(client, itoken):
    payload = {"peer": "peer-42", "client_name": "Иван", "subject": "Бампер"}
    first = client.post(
        "/v1/integration/tickets",
        json=payload,
        headers={"X-Integration-Token": TOKEN},
    )
    assert first.status_code == 201
    assert first.json()["created"] is True

    second = client.post(
        "/v1/integration/tickets",
        json=payload,
        headers={"X-Integration-Token": TOKEN},
    )
    assert second.status_code == 200
    assert second.json()["created"] is False
    assert second.json()["ticket"]["id"] == first.json()["ticket"]["id"]


# ==================== Ответы мастеров (исходящие) ====================


def _master_headers():
    """Заголовки мастера, уже зарегистрированного в текущей тестовой БД."""
    from api import auth

    instance = make_instance()
    auth.register(instance, "Фёдор Семёнов", None)
    return {auth.HEADER_NAME: instance}


def _accepted_ticket(client, headers, itoken, **message_fields):
    """Заявка, взятая мастером, — так сообщение мастера вообще может уйти."""
    body = post_message(client, token=TOKEN, **message_fields).json()
    ticket_id = body["ticket"]["id"]
    response = client.post(f"/v1/tickets/{ticket_id}/accept", headers=headers)
    assert response.status_code == 200, response.text
    return ticket_id


def test_master_reply_is_claimed_by_integration(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)

    sent = client.post(
        "/v1/messages",
        json={
            "ticket_id": ticket_id,
            "client_msg_id": str(uuid.uuid4()),
            "text": "Приезжайте в четверг",
        },
        headers=headers,
    )
    assert sent.status_code == 202, sent.text

    claim = client.get(
        "/v1/integration/outbox?wait=0",
        headers={"X-Integration-Token": TOKEN},
    )
    assert claim.status_code == 200
    message = claim.json()["messages"][0]
    assert message["peer"] == "viber-peer-1"
    assert message["sender_name"] == "Фёдор Семёнов"
    assert message["text"] == "Приезжайте в четверг"
    assert message["display_text"].startswith("Ответ от Фёдор Семёнов")
    assert message["channel"] == "viber"


def test_claimed_message_goes_sending_then_sent(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)
    client.post(
        "/v1/messages",
        json={"ticket_id": ticket_id, "client_msg_id": str(uuid.uuid4()), "text": "Ответ"},
        headers=headers,
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    assert message["outbox_id"] > 0

    ack = client.post(
        f"/v1/integration/outbox/{message['outbox_id']}/sent", headers=token
    )
    assert ack.status_code == 200
    assert ack.json()["delivery"] == "sent"

    history = client.get(f"/v1/tickets/{ticket_id}/messages", headers=headers).json()
    assert history["messages"][-1]["delivery"] == "sent"

    # Идемпотентно: повторное подтверждение не ломает статус.
    again = client.post(
        f"/v1/integration/outbox/{message['outbox_id']}/sent", headers=token
    )
    assert again.status_code == 200


def test_queue_is_fifo_and_claim_is_exclusive(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)
    for text in ("первый", "второй"):
        client.post(
            "/v1/messages",
            json={"ticket_id": ticket_id, "client_msg_id": str(uuid.uuid4()), "text": text},
            headers=headers,
        )

    token = {"X-Integration-Token": TOKEN}
    first = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"]
    second = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"]

    # Порядок — как в очереди, старое уходит раньше нового.
    assert [m["text"] for m in first + second] == ["первый", "второй"]

    # Забранное не выдаётся повторно, пока не подтверждено или не истечёт
    # аренда: иначе клиент получил бы ответ дважды.
    third = client.get("/v1/integration/outbox?wait=0", headers=token)
    assert third.status_code == 204


def test_failed_ack_returns_message_to_queue(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)
    client.post(
        "/v1/messages",
        json={"ticket_id": ticket_id, "client_msg_id": str(uuid.uuid4()), "text": "Ответ"},
        headers=headers,
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    client.post(
        f"/v1/integration/outbox/{message['outbox_id']}/failed",
        json={"error": "сеть недоступна"},
        headers=token,
    )

    retried = client.get("/v1/integration/outbox?wait=0", headers=token)
    assert retried.status_code == 200
    assert retried.json()["messages"][0]["outbox_id"] == message["outbox_id"]


def test_stale_lease_is_reclaimed(client, headers, itoken):
    """Упавшее приложение не крадёт ответ навсегда: аренда истекает."""
    from datetime import datetime, timedelta

    from api.db import transaction

    ticket_id = _accepted_ticket(client, headers, itoken)
    client.post(
        "/v1/messages",
        json={"ticket_id": ticket_id, "client_msg_id": str(uuid.uuid4()), "text": "Ответ"},
        headers=headers,
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]

    expired = (datetime.now() - timedelta(seconds=180)).isoformat()
    with transaction() as connection:
        connection.execute(
            "UPDATE api_outbox SET claimed_at = ? WHERE id = ?",
            (expired, message["outbox_id"]),
        )

    again = client.get("/v1/integration/outbox?wait=0", headers=token)
    assert again.status_code == 200
    assert again.json()["messages"][0]["outbox_id"] == message["outbox_id"]


def test_exhausted_lease_marks_message_failed(client, headers, itoken):
    """Пять подряд неподтверждённых захватов — сообщение уходит в failed.

    Иначе очередь висла бы на строке вечно: аренда возвращает её в pending,
    а лимит попыток её оттуда уже не берёт.
    """
    from datetime import datetime, timedelta

    from api.db import reading, transaction

    ticket_id = _accepted_ticket(client, headers, itoken)
    client.post(
        "/v1/messages",
        json={"ticket_id": ticket_id, "client_msg_id": str(uuid.uuid4()), "text": "Ответ"},
        headers=headers,
    )

    token = {"X-Integration-Token": TOKEN}
    expired = (datetime.now() - timedelta(seconds=180)).isoformat()
    for _ in range(5):
        claim = client.get("/v1/integration/outbox?wait=0", headers=token)
        assert claim.status_code == 200
        outbox_id = claim.json()["messages"][0]["outbox_id"]
        with transaction() as connection:
            connection.execute(
                "UPDATE api_outbox SET claimed_at = ? WHERE id = ?", (expired, outbox_id)
            )

    assert client.get("/v1/integration/outbox?wait=0", headers=token).status_code == 204

    with reading() as connection:
        row = connection.execute(
            "SELECT status FROM api_outbox WHERE id = ?", (outbox_id,)
        ).fetchone()
        delivery = connection.execute(
            "SELECT delivery FROM messages WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
    assert row["status"] == "failed"
    assert delivery["delivery"] == "failed"


def test_unknown_outbox_id_is_404(client, itoken):
    response = client.post(
        "/v1/integration/outbox/999999/sent",
        headers={"X-Integration-Token": TOKEN},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "outbox_not_found"


# ==================== Сервисные уведомления ====================


def test_no_service_notifications_for_integration_channel(client, headers, itoken):
    """Принятие и закрытие не порождают строк в очереди вайбер-канала."""
    from api.db import reading

    ticket_id = _accepted_ticket(client, headers, itoken)
    client.post(
        f"/v1/tickets/{ticket_id}/close",
        json={"reason": "ремонт выполнен"},
        headers=headers,
    )
    client.post(
        f"/v1/tickets/{ticket_id}/reopen",
        headers=headers,
    )

    with reading() as connection:
        rows = connection.execute(
            "SELECT channel, payload FROM api_outbox WHERE ticket_id = ?", (ticket_id,)
        ).fetchall()

    assert rows == [], f"Сервисные сообщения попали в очередь: {[dict(r) for r in rows]}"


def test_telegram_tickets_get_no_service_notifications(client, headers, itoken):
    """Регрессия: уведомления клиенту телеграм-заявки больше не ставятся."""
    from datetime import datetime

    from api.db import reading, transaction

    ticket_id = "90001"
    with transaction() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO tickets
                (id, source, client_id, client_name, text, status, created_at, subject)
            VALUES (?, 'telegram', '777', 'Иван', 'Тормоза', 'new', ?, 'Тормоза')
            """,
            (ticket_id, datetime.now().isoformat()),
        )
    client.post(f"/v1/tickets/{ticket_id}/accept", headers=headers)
    client.post(f"/v1/tickets/{ticket_id}/close", headers=headers)

    with reading() as connection:
        channels = [
            row["channel"]
            for row in connection.execute(
                "SELECT channel FROM api_outbox WHERE ticket_id = ?", (ticket_id,)
            )
        ]
    assert channels == [], f"Сервисные сообщения попали в очередь: {channels}"


# ==================== Вложения ====================


def test_master_attachment_is_downloadable(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)
    upload = client.post(
        "/v1/attachments",
        files={"file": ("photo.jpg", b"\xff\xd8\xff\xe0fake", "image/jpeg")},
        data={"ticket_id": ticket_id},
        headers=headers,
    )
    assert upload.status_code == 201, upload.text
    attachment_id = upload.json()["attachment"]["attachment_id"]

    client.post(
        "/v1/messages",
        json={
            "ticket_id": ticket_id,
            "client_msg_id": str(uuid.uuid4()),
            "text": "Смотрите фото",
            "attachments": [{"attachment_id": attachment_id}],
        },
        headers=headers,
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    assert message["attachments"][0]["attachment_id"] == attachment_id

    download = client.get(
        f"/v1/integration/attachments/{attachment_id}", headers=token
    )
    assert download.status_code == 200
    assert download.content.startswith(b"\xff\xd8\xff\xe0")


def test_foreign_channel_attachment_is_404(client, headers, itoken):
    """Вложение телеграм-заявки через API интеграции не отдаётся."""
    from datetime import datetime

    from api.db import transaction

    with transaction() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO tickets
                (id, source, client_id, client_name, text, status, created_at, subject)
            VALUES ('90002', 'telegram', '778', 'Иван', 'Фото', 'new', ?, 'Фото')
            """,
            (datetime.now().isoformat(),),
        )
    upload = client.post(
        "/v1/attachments",
        files={"file": ("doc.pdf", b"%PDF-1.4 fake", "application/pdf")},
        data={"ticket_id": "90002"},
        headers=headers,
    )
    attachment_id = upload.json()["attachment"]["attachment_id"]

    response = client.get(
        f"/v1/integration/attachments/{attachment_id}",
        headers={"X-Integration-Token": TOKEN},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "attachment_not_found"


# ==================== Время сообщений (sent_at) ====================


def test_sent_at_is_stored_as_message_time(client, itoken):
    """Время клиента из мессенджера, а не время пересылки ботом."""
    body = post_message(client, token=TOKEN, sent_at="2026-12-07T14:05:31").json()
    assert body["message"]["created_at"] == "2026-12-07T14:05:31"


def test_sent_at_normalizes_milliseconds_to_seconds(client, itoken):
    body = post_message(client, token=TOKEN, sent_at="2026-12-07T14:05:31.789123").json()
    assert body["message"]["created_at"] == "2026-12-07T14:05:31"


def test_sent_at_accepts_unix_seconds(client, itoken):
    epoch = str(int(datetime(2026, 12, 7, 14, 5, 31).timestamp()))
    body = post_message(client, token=TOKEN, sent_at=epoch).json()
    assert body["message"]["created_at"] == "2026-12-07T14:05:31"


def test_sent_at_accepts_timezone_offset(client, itoken):
    """Чужой пояс приводится к локальному — как все времена в БД."""
    body = post_message(client, token=TOKEN, sent_at="2026-12-07T14:05:31+03:00").json()
    expected = (
        datetime.fromisoformat("2026-12-07T14:05:31+03:00")
        .astimezone()
        .replace(tzinfo=None)
        .isoformat(timespec="seconds")
    )
    assert body["message"]["created_at"] == expected


def test_invalid_sent_at_is_rejected(client, itoken):
    """Нераспознанное время нельзя подменить молча: на нём очерёдность."""
    response = post_message(client, token=TOKEN, sent_at="вчера")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_missing_sent_at_falls_back_to_server_time(client, itoken):
    body = post_message(client, token=TOKEN).json()
    created = datetime.fromisoformat(body["message"]["created_at"])
    assert abs((datetime.now() - created).total_seconds()) < 60


# ==================== Файлы клиентов (входящие вложения) ====================


def upload_file(client, token=None, *, content=b"\xff\xd8\xff\xe0fake",
                filename="photo.jpg", mime="image/jpeg", **fields):
    """Файл клиента из внешнего мессенджера (multipart)."""
    headers = {"X-Integration-Token": token} if token else {}
    data = {"peer": "viber-peer-1", **{k: v for k, v in fields.items() if v is not None}}
    return client.post(
        "/v1/integration/attachments",
        files={"file": (filename, content, mime)},
        data=data,
        headers=headers,
    )


def test_client_file_creates_ticket_and_message(client, itoken):
    body = upload_file(
        client, TOKEN, sent_at="2026-12-07T14:05:31", file_id="viber-1-0"
    ).json()

    assert body["created"] is True
    assert body["duplicate"] is False
    assert body["ticket"]["channel"] == "viber"
    assert body["ticket"]["peer"] == "viber-peer-1"

    message = body["message"]
    assert message["sender"] == "client"
    assert message["created_at"] == "2026-12-07T14:05:31"
    assert message["attachments"][0]["attachment_id"] == body["attachment_id"]
    assert message["attachments"][0]["filename"] == "photo.jpg"
    assert message["attachments"][0]["kind"] == "photo"


def test_client_file_is_visible_and_downloadable_by_master(client, headers, itoken):
    body = upload_file(client, TOKEN, sent_at="2026-12-07T14:05:31").json()
    ticket_id = body["ticket"]["id"]
    accepted = client.post(f"/v1/tickets/{ticket_id}/accept", headers=headers)
    assert accepted.status_code == 200, accepted.text

    history = client.get(
        f"/v1/tickets/{ticket_id}/messages", headers=headers
    ).json()["messages"]
    assert len(history) == 1
    assert history[0]["attachments"][0]["filename"] == "photo.jpg"
    assert history[0]["created_at"] == "2026-12-07T14:05:31"

    download = client.get(f"/v1/attachments/{body['attachment_id']}", headers=headers)
    assert download.status_code == 200
    assert download.content.startswith(b"\xff\xd8\xff\xe0")


def test_file_without_caption_uses_filename_as_subject(client, itoken):
    body = upload_file(client, TOKEN, filename="Договор.pdf", mime="application/pdf").json()
    assert body["ticket"]["subject"] == "Договор.pdf"
    assert body["message"]["text"] == ""


def test_caption_becomes_message_text(client, itoken):
    body = upload_file(client, TOKEN, text="Вот чек").json()
    assert body["message"]["text"] == "Вот чек"
    assert body["ticket"]["subject"] == "Вот чек"


def test_several_files_share_time_and_order_by_seq(client, itoken):
    """Несколько файлов одного сообщения — последовательными запросами."""
    first = upload_file(
        client, TOKEN, sent_at="2026-12-07T14:05:31", file_id="viber-2-0"
    ).json()
    second = upload_file(
        client,
        TOKEN,
        sent_at="2026-12-07T14:05:31",
        file_id="viber-2-1",
        filename="doc.pdf",
        mime="application/pdf",
    ).json()

    assert first["ticket"]["id"] == second["ticket"]["id"]
    assert first["message"]["created_at"] == second["message"]["created_at"]
    assert second["message"]["seq"] == first["message"]["seq"] + 1


def test_duplicate_file_id_does_not_duplicate(client, itoken):
    first = upload_file(client, TOKEN, file_id="viber-3-0").json()
    again = upload_file(client, TOKEN, file_id="viber-3-0").json()

    assert again["duplicate"] is True
    assert again["message"]["id"] == first["message"]["id"]
    assert again["attachment_id"] == first["attachment_id"]

    history = client.get(
        f"/v1/tickets/{first['ticket']['id']}/messages", headers=_master_headers()
    )
    assert len(history.json()["messages"]) == 1


def test_file_goes_to_open_ticket_of_peer(client, itoken):
    first = post_message(client, token=TOKEN).json()
    body = upload_file(client, TOKEN).json()

    assert body["created"] is False
    assert body["ticket"]["id"] == first["ticket"]["id"]
    assert body["message"]["seq"] == 2


def test_file_upload_requires_token(client, itoken):
    response = upload_file(client)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_empty_peer_is_rejected(client, itoken):
    response = upload_file(client, TOKEN, peer="  ")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_invalid_sent_at_on_file_is_rejected(client, itoken):
    response = upload_file(client, TOKEN, sent_at="not-a-date")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_any_file_type_is_accepted(client, itoken):
    """Белого списка mime-типов нет: клиент может прислать любой файл."""
    response = upload_file(
        client, TOKEN, filename="setup.exe", mime="application/x-msdownload", content=b"MZ"
    )
    assert response.status_code == 200, response.text
    attachment = response.json()["message"]["attachments"][0]
    assert attachment["filename"] == "setup.exe"
    assert attachment["kind"] == "file"


def test_video_and_audio_from_client_are_allowed(client, itoken):
    """Видео и аудио проходят и попадают в историю как обычные файлы."""
    video = upload_file(
        client, TOKEN, filename="clip.mp4", mime="video/mp4", content=b"\x00\x00fake"
    )
    assert video.status_code == 200, video.text

    voice = upload_file(
        client,
        TOKEN,
        filename="voice.m4a",
        mime="audio/mp4",
        content=b"\x00\x00fake",
        file_id="viber-voice-1",
    )
    assert voice.status_code == 200, voice.text
    assert voice.json()["message"]["attachments"][0]["kind"] == "file"


def test_oversized_file_is_413(client, itoken):
    """Файл больше предела отклоняется до записи на диск."""
    response = upload_file(client, TOKEN, content=b"x" * (20 * 1024 * 1024 + 1))
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


# ==================== Файлы от мастера (исходящие) ====================


def _master_send_file(
    client, headers, ticket_id, *, content, filename, mime, text=""
):
    """Мастер грузит файл и отправляет сообщение с ним — как приложение мастера.

    Загрузка без ticket_id (нормальный путь приложения): файл привязывается
    к заявке в момент отправки сообщения.
    """
    upload = client.post(
        "/v1/attachments",
        files={"file": (filename, content, mime)},
        headers=headers,
    )
    assert upload.status_code == 201, upload.text
    attachment_id = upload.json()["attachment"]["attachment_id"]

    sent = client.post(
        "/v1/messages",
        json={
            "ticket_id": ticket_id,
            "client_msg_id": str(uuid.uuid4()),
            "text": text,
            "attachments": [{"attachment_id": attachment_id}],
        },
        headers=headers,
    )
    assert sent.status_code == 202, sent.text
    return attachment_id


def test_master_video_reaches_integration_with_metadata(client, headers, itoken):
    """Бот узнаёт из очереди, что пришло видео, и скачивает его отсюда."""
    content = b"\x00\x00fake-video"
    ticket_id = _accepted_ticket(client, headers, itoken)
    attachment_id = _master_send_file(
        client, headers, ticket_id,
        content=content, filename="clip.mp4", mime="video/mp4", text="Смотрите видео",
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    attachment = message["attachments"][0]
    assert attachment["attachment_id"] == attachment_id
    assert attachment["kind"] == "file"
    assert attachment["mime_type"] == "video/mp4"
    assert attachment["filename"] == "clip.mp4"
    assert attachment["size"] == len(content)

    download = client.get(f"/v1/integration/attachments/{attachment_id}", headers=token)
    assert download.status_code == 200
    assert download.content == content
    assert download.headers["content-type"] == "video/mp4"
    assert "clip.mp4" in download.headers["content-disposition"]


def test_file_only_reply_has_clean_display_text(client, headers, itoken):
    """Сообщение только с файлом: подпись без хвостовых пустых строк."""
    ticket_id = _accepted_ticket(client, headers, itoken)
    _master_send_file(
        client, headers, ticket_id,
        content=b"\xff\xd8\xff\xe0fake", filename="photo.jpg", mime="image/jpeg",
    )

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    assert message["text"] == ""
    assert message["attachments"][0]["kind"] == "photo"
    assert message["display_text"].startswith("Ответ от Фёдор Семёнов, ")
    assert message["display_text"].endswith(":")
    assert "\n" not in message["display_text"]


def test_multiple_files_in_one_reply_are_all_delivered(client, headers, itoken):
    ticket_id = _accepted_ticket(client, headers, itoken)

    uploaded = []
    for filename, mime, content in (
        ("photo.jpg", "image/jpeg", b"\xff\xd8fake"),
        ("doc.pdf", "application/pdf", b"%PDF-1.4"),
    ):
        upload = client.post(
            "/v1/attachments",
            files={"file": (filename, content, mime)},
            headers=headers,
        )
        assert upload.status_code == 201, upload.text
        uploaded.append(upload.json()["attachment"]["attachment_id"])

    sent = client.post(
        "/v1/messages",
        json={
            "ticket_id": ticket_id,
            "client_msg_id": str(uuid.uuid4()),
            "text": "Фото и чек",
            "attachments": [{"attachment_id": item} for item in uploaded],
        },
        headers=headers,
    )
    assert sent.status_code == 202, sent.text

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    assert [a["attachment_id"] for a in message["attachments"]] == uploaded

    for attachment_id in uploaded:
        assert client.get(
            f"/v1/integration/attachments/{attachment_id}", headers=token
        ).status_code == 200


def test_deleted_attachment_is_skipped_in_outbox(client, headers, itoken):
    """Файл удалили, пока сообщение стояло в очереди: id не отдаётся.

    Иначе бот получил бы attachment_id, который всегда 404, и ретраил бы
    всё сообщение до исчерпания попыток.
    """
    from api import attachments as attachments_service

    ticket_id = _accepted_ticket(client, headers, itoken)
    attachment_id = _master_send_file(
        client, headers, ticket_id,
        content=b"\xff\xd8fake", filename="photo.jpg", mime="image/jpeg",
        text="Файл был, но пропал",
    )
    assert attachments_service.delete(attachment_id) is True

    token = {"X-Integration-Token": TOKEN}
    message = client.get("/v1/integration/outbox?wait=0", headers=token).json()["messages"][0]
    assert message["attachments"] == []
    assert message["text"] == "Файл был, но пропал"

    ack = client.post(
        f"/v1/integration/outbox/{message['outbox_id']}/sent", headers=token
    )
    assert ack.status_code == 200
