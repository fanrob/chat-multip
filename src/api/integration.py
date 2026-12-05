"""API внешних приложений — вайбер-бот и ему подобные.

Внешнее приложение в локальной сети пересылает сюда реплики клиентов и
забирает ответы мастеров, само не разбираясь ни в заявках, ни в статусах:

    POST /messages                  реплика клиента (заявка — автоматически)
    POST /tickets                   явное создание заявки, если оно нужно
    GET  /outbox                    long-poll: ответы мастера клиенту
    POST /outbox/{id}/sent|failed   подтверждение (или сбой) отправки
    GET  /attachments/{id}          файлы, прикреплённые мастером

Что сюда принципиально не приходит: сервисные уведомления клиенту (принятие,
закрытие, переоткрытие) — их больше нет вообще, в очередь они не ставятся.
Внешнему приложению нужны только реплики «мастер ↔ клиент».

Почему исходящие идут через очередь, а не через события: `api_outbox` —
готовая FIFO-очередь с FIFO-порядком внутри заявки, статусами доставки
(queued → sending → sent) и подсчётом попыток. Лента событий (GET /sync)
наоборот персональна по master_uid и дублирует одно сообщение по числу
получателей — внешнему приложению она не годится.

Авторизация — общий токен из settings (ключ `integration_token`) в заголовке
`X-Integration-Token`. Токен не задан — доступ открыт: это режим локальной
сети, как пустой api_instance_allowlist у приложения мастера.
"""

import hmac
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import FileResponse, JSONResponse, Response

from api import attachments as attachments_service
from api import errors, store
from api.db import reading
from api.schemas import (
    IntegrationMessageCreate,
    IntegrationMessageResponse,
    IntegrationTicketCreate,
    IntegrationTicketResponse,
    OutboxAckResponse,
    OutboxFailRequest,
    OutgoingAttachment,
    OutgoingMessage,
    OutgoingMessagesResponse,
)
from outbox_queue import (
    DELIVERY_FAILED,
    DELIVERY_SENT,
    OutboxItem,
    claim_next_leased,
    get_item,
    mark_failed,
    mark_sent,
)

logger = logging.getLogger(__name__)

router = APIRouter()

#: Заголовок с токеном и ключ в таблице settings, где он хранится.
TOKEN_HEADER = "X-Integration-Token"
TOKEN_SETTING = "integration_token"

#: Канал по умолчанию: первым внешним приложением стал вайбер-бот.
DEFAULT_CHANNEL = "viber"

#: Канал — слаг: строчные латинские, цифры, '-' и '_' (проверка и в Query,
#: и в телах запросов, чтобы не плодить разные форматы ошибок).
CHANNEL_PATTERN = r"^[a-z][a-z0-9_\-]{0,31}$"

#: Долгий опрос: как у GET /v1/sync, но короче — приложение и так опрашивает.
DEFAULT_WAIT_SECONDS = 25
MAX_WAIT_SECONDS = 60

#: Как часто проверять очередь, пока ждём. Пул потоков держит по одному
#: висящему потоку на приложение, как и у синхронизации мастера.
POLL_INTERVAL_SECONDS = 1.0

#: Максимум сообщений за один запрос. Больше одного брать стоит, только если
#: приложение само темпирует отправку: очереди важен порядок, а не скорость.
MAX_CLAIM = 10


# ==================== Авторизация ====================


def _setting(key: str) -> str:
    with reading() as connection:
        row = connection.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
    return (row["value"] if row else "") or ""


async def current_integration(
    x_integration_token: str = Header(
        default=None,
        alias=TOKEN_HEADER,
        description="Общий токен из settings.integration_token",
    ),
) -> None:
    """Зависимость: проверяет токен внешнего приложения.

    Пустой токен в settings — режим локальной сети, запросы принимаются без
    заголовка. Заполненный — сравнение за постоянное время (hmac), чтобы по
    времени ответа нельзя было подбирать токен посимвольно.
    """
    expected = _setting(TOKEN_SETTING)
    if not expected:
        return
    if not x_integration_token or not hmac.compare_digest(x_integration_token, expected):
        logger.warning("Отклонён запрос с неверным %s", TOKEN_HEADER)
        raise errors.invalid_token()


#: Эндпоинты интеграции требуют токен.
RequireIntegration = Depends(current_integration)


# ==================== Заявки и входящие сообщения ====================


@router.post(
    "/messages",
    response_model=IntegrationMessageResponse,
    status_code=200,
    tags=["integration"],
)
def receive_message(payload: IntegrationMessageCreate, _: None = RequireIntegration) -> Any:
    """Реплика клиента из внешнего мессенджера.

    Заявка заводится автоматически, если у собеседника нет открытой: внешнему
    приложению не нужно знать, что такое заявка и какие у неё статусы.

    `created=true` — заявка создана именно этим запросом; `duplicate=true` —
    сообщение уже было обработано (ретрай при потере ответа), дублей в
    истории не появится.
    """
    if not payload.text.strip():
        raise errors.validation_error("Нужен текст сообщения", peer=payload.peer)

    data = store.receive_external_message(
        channel=payload.channel,
        peer=payload.peer,
        text=payload.text,
        sender_name=payload.sender_name,
        msg_id=payload.msg_id,
        subject=payload.subject,
        client_name=payload.client_name,
    )
    return IntegrationMessageResponse(**data)


@router.post(
    "/tickets",
    response_model=IntegrationTicketResponse,
    status_code=201,
    tags=["integration"],
)
def create_ticket(payload: IntegrationTicketCreate, _: None = RequireIntegration) -> Any:
    """Создаёт заявку явно — для приложений, которым нужно инициировать её
    сами, а не ждать первого сообщения клиента.

    Если у собеседника уже есть открытая заявка, возвращается она
    (`created=false`): повтор запроса при потере ответа не плодит дубли.
    """
    data = store.create_external_ticket(
        channel=payload.channel,
        peer=payload.peer,
        client_name=payload.client_name,
        subject=payload.subject,
        text=payload.text,
    )
    response = IntegrationTicketResponse(**data)
    # 201 — заявка создана, 200 — существующая.
    return JSONResponse(
        status_code=201 if data["created"] else 200,
        content=response.model_dump(mode="json"),
    )


# ==================== Исходящие сообщения (ответы мастеров) ====================


def _hhmm(iso: Optional[str]) -> str:
    try:
        return datetime.fromisoformat(iso or "").strftime("%H:%M")
    except ValueError:
        return datetime.now().strftime("%H:%M")


def _display_text(payload: Dict[str, Any], created_at: str) -> str:
    """Текст для клиента в формате, который клиенты уже знают:
    «Ответ от {ФИО}, {время}: {текст}» (как в telegram_bot.outbox)."""
    text = payload.get("text") or ""
    author = payload.get("author") or "Мастер"
    return f"Ответ от {author}, {_hhmm(created_at)}:\n\n{text}"


def _attachments(payload: Dict[str, Any]) -> List[OutgoingAttachment]:
    result: List[OutgoingAttachment] = []
    for attachment_id in payload.get("attachments") or []:
        meta = attachments_service.get_meta(attachment_id) or {}
        result.append(
            OutgoingAttachment(
                attachment_id=attachment_id,
                filename=meta.get("filename") or "",
                mime_type=meta.get("mime_type") or "",
                size=meta.get("size") or 0,
            )
        )
    return result


def _to_outgoing(item: OutboxItem, peer: str, client_name: str) -> OutgoingMessage:
    payload = item.payload
    return OutgoingMessage(
        outbox_id=item.id,
        message_id=item.message_id,
        ticket_id=item.ticket_id,
        channel=item.channel,
        peer=peer,
        client_name=client_name,
        sender_name=payload.get("author") or "",
        text=payload.get("text") or "",
        display_text=_display_text(payload, item.created_at),
        created_at=item.created_at,
        attachments=_attachments(payload),
    )


def _claim_batch(channel: str, limit: int) -> List[OutgoingMessage]:
    """Забирает до limit строк очереди канала.

    Строка без заявки (её удалили) не отдаётся, а помечается неудачной
    навсегда — иначе очередь застряла бы на ней и ответы клиенту перестали
    бы уходить.
    """
    claimed: List[OutgoingMessage] = []
    while len(claimed) < limit:
        item = claim_next_leased(channel)
        if item is None:
            break

        with reading() as connection:
            ticket = connection.execute(
                "SELECT client_id, client_name FROM tickets WHERE id = ?",
                (item.ticket_id,),
            ).fetchone()
        if ticket is None:
            mark_failed(item, "Заявка не найдена", permanent=True)
            continue

        claimed.append(
            _to_outgoing(item, ticket["client_id"] or "", ticket["client_name"] or "")
        )
    return claimed


@router.get(
    "/outbox",
    response_model=OutgoingMessagesResponse,
    responses={204: {"description": "За время ожидания ответов мастеров не появилось"}},
    tags=["integration"],
)
def claim_outgoing(
    channel: str = Query(default=DEFAULT_CHANNEL, pattern=CHANNEL_PATTERN),
    limit: int = Query(default=1, ge=1, le=MAX_CLAIM),
    wait: int = Query(default=DEFAULT_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS),
    _: None = RequireIntegration,
) -> Any:
    """Ответы мастера, ждущие отправки клиенту (long-poll).

    Забирает самое старое сообщение (или до `limit` штук), ставит его в
    `sending` и возвращает вместе с адресатом `peer`. Приложение отправляет
    его клиенту и подтверждает через `POST /outbox/{id}/sent`.

    Если за `wait` секунд ответов не было — `204 No Content`. `wait=0` —
    обычный опрос без ожидания.

    Аренда: если приложение упало между получением и подтверждением, строка
    через 120 секунд вернётся в очередь и её заберёт следующий запрос.
    """
    deadline = time.monotonic() + wait
    while True:
        messages = _claim_batch(channel, limit)
        if messages:
            return OutgoingMessagesResponse(messages=messages)
        if time.monotonic() >= deadline:
            return Response(status_code=204)
        time.sleep(POLL_INTERVAL_SECONDS)


def _load_item(outbox_id: int, channel: str) -> OutboxItem:
    item = get_item(outbox_id, channel)
    if item is None:
        raise errors.outbox_not_found(outbox_id)
    return item


@router.post("/outbox/{outbox_id}/sent", response_model=OutboxAckResponse, tags=["integration"])
def ack_sent(
    outbox_id: int,
    channel: str = Query(default=DEFAULT_CHANNEL, pattern=CHANNEL_PATTERN),
    _: None = RequireIntegration,
) -> OutboxAckResponse:
    """Сообщение доставлено клиенту: delivery становится `sent`.

    Идемпотентно: повторное подтверждение ничего не меняет.
    """
    item = _load_item(outbox_id, channel)
    if item.status != "sent":
        mark_sent(item)
    return OutboxAckResponse(ok=True, delivery=DELIVERY_SENT)


@router.post(
    "/outbox/{outbox_id}/failed",
    response_model=OutboxAckResponse,
    tags=["integration"],
)
def ack_failed(
    outbox_id: int,
    payload: Optional[OutboxFailRequest] = None,
    channel: str = Query(default=DEFAULT_CHANNEL, pattern=CHANNEL_PATTERN),
    _: None = RequireIntegration,
) -> OutboxAckResponse:
    """Отправка не удалась: сообщение возвращается в очередь.

    Пока попыток меньше пяти — на повторной доставке, иначе уходит в `failed`
    и мастер увидит статус «не доставлено».
    """
    item = _load_item(outbox_id, channel)
    if item.status == "failed":
        return OutboxAckResponse(ok=True, delivery=DELIVERY_FAILED)
    error = (payload.error if payload else None) or "Внешнее приложение сообщило о сбое"
    mark_failed(item, error)
    return OutboxAckResponse(ok=True, delivery=DELIVERY_FAILED)


# ==================== Вложения ====================


@router.get("/attachments/{attachment_id}", tags=["integration"])
def download_attachment(
    attachment_id: str,
    channel: str = Query(default=DEFAULT_CHANNEL, pattern=CHANNEL_PATTERN),
    _: None = RequireIntegration,
) -> FileResponse:
    """Файл, прикреплённый мастером к ответу клиенту.

    Доступ только к вложениям заявок этого канала: чужой файл (из телеграм-
    или почтовой заявки) по API интеграции не отдаётся.
    """
    with reading() as connection:
        row = connection.execute(
            """
            SELECT a.id, t.source
            FROM api_attachments a
            JOIN tickets t ON t.id = a.ticket_id
            WHERE a.id = ?
            """,
            (attachment_id,),
        ).fetchone()
    if not row or (row["source"] or "telegram") != channel:
        # Не отличаем «нет файла» от «чужой канал» — иначе по коду ответа
        # можно было бы перебором обнаружить вложения других заявок.
        raise errors.attachment_not_found(attachment_id)

    resolved = attachments_service.resolve_for_delivery(attachment_id)

    # Content-Disposition с ASCII-заглушкой: русские имена в HTTP-заголовке
    # недопустимы, поэтому кодируем UTF-8 по RFC 5987.
    name = resolved["filename"]
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "_")
    disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'

    return FileResponse(
        path=resolved["path"],
        media_type=resolved["mime_type"],
        headers={
            "Content-Disposition": disposition,
            "Content-Length": str(resolved["size"]),
        },
    )
