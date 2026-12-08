"""API внешних приложений — вайбер-бот и ему подобные.

Внешнее приложение в локальной сети пересылает сюда реплики клиентов и
забирает ответы мастеров, само не разбираясь ни в заявках, ни в статусах:

    POST /messages                  реплика клиента (заявка — автоматически)
    POST /attachments               файл от клиента (заявка — автоматически)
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

Время сообщений: входящее (клиент → мастер) задаёт внешнее приложение через
`sent_at` — так история показывает время отправки в мессенджере, а не время
пересылки (см. parse_sent_at). Исходящее (мастер → клиент) — время сервера
в момент ответа мастера; порядок FIFO очереди и так гарантирует очерёдность.

Авторизация — общий токен из settings (ключ `integration_token`) в заголовке
`X-Integration-Token`. Токен не задан — доступ открыт: это режим локальной
сети, как пустой api_instance_allowlist у приложения мастера.
"""

import hmac
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

from api import attachments as attachments_service
from api import errors, store
from api.db import reading
from api.schemas import (
    MAX_ATTACHMENT_BYTES,
    IntegrationFileResponse,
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


# ==================== Время сообщений ====================


def parse_sent_at(value: Optional[str]) -> Optional[str]:
    """Нормализует время сообщения из внешнего приложения к формату БД.

    Принимает ISO 8601 («2026-12-07T12:34:56», с долями секунды и с поясом,
    вплоть до «Z») либо unix-время: 10 цифр — секунды, 13 — миллисекунды.

    Возвращает локальное наивное время с точностью до секунды — ровно в том
    виде, в каком его пишет `datetime.now().isoformat()`, — чтобы время
    сообщения сравнивалось со всеми остальными строками БД как строки одного
    формата (порядок в истории всё равно задаёт seq, здесь важна именно
    читаемость и отсутствие сюрпризов при сортировке).

    Пустое значение — None (время сервера); нераспознанное — 422, молча
    подменять время нельзя: очередь сообщений как раз на нём и держится.
    """
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None

    moment: Optional[datetime] = None
    if raw.isdigit() and len(raw) in (10, 13):
        # Unix-время: секунды (10 цифр) или миллисекунды (13). Без tz намеренно:
        # нужно наивное локальное время — как у datetime.now() во всей БД.
        moment = datetime.fromtimestamp(  # noqa: DTZ006
            int(raw) / (1000 if len(raw) == 13 else 1)
        )
    else:
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            moment = None

    if moment is None:
        raise errors.validation_error(
            "sent_at — время сообщения: ISO 8601 (2026-12-07T12:34:56) "
            "или unix-время в секундах",
            field="sent_at",
            sent_at=value,
        )

    if moment.tzinfo is not None:
        # Чужой пояс приводим к локальному: остальные времена в БД — наивные
        # локальные (datetime.now()), сравнивать их с учётом пояса нельзя.
        moment = moment.astimezone().replace(tzinfo=None)
    return moment.isoformat(timespec="seconds")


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
        sent_at=parse_sent_at(payload.sent_at),
    )
    return IntegrationMessageResponse(**data)


def _duplicate_file_response(message: Dict[str, Any]) -> IntegrationFileResponse:
    """Ответ на повторную загрузку того же файла: ничего не изменилось."""
    with reading() as connection:
        ticket = store.external_ticket(connection, message["ticket_id"])
    attachments = message.get("attachments") or []
    return IntegrationFileResponse(
        created=False,
        duplicate=True,
        ticket=ticket,
        message=message,
        attachment_id=attachments[0]["attachment_id"] if attachments else "",
    )


@router.post(
    "/attachments",
    response_model=IntegrationFileResponse,
    status_code=200,
    tags=["integration"],
)
def receive_client_file(
    file: UploadFile = File(description="Файл из мессенджера: фото, видео, документ"),
    peer: str = Form(description="Чат, из которого пришёл файл (viber_id и т.п.)"),
    channel: str = Form(default=DEFAULT_CHANNEL, max_length=32),
    sent_at: Optional[str] = Form(
        default=None,
        max_length=40,
        description="Время сообщения: ISO 8601 или unix-секунды",
    ),
    file_id: Optional[str] = Form(
        default=None,
        max_length=200,
        description="Ключ идемпотентности: уникален на файл, повтор не создаст дубль",
    ),
    sender_name: str = Form(default="", max_length=200),
    client_name: str = Form(default="", max_length=200),
    text: str = Form(default="", max_length=4000, description="Подпись к файлу"),
    _: None = RequireIntegration,
) -> Any:
    """Файл, присланный клиентом, — фото из Viber и любые другие вложения.

    Файл сразу становится сообщением в истории заявки: заявка заводится
    автоматически, как и для текстовой реплики. Время — `sent_at` из
    мессенджера, поэтому история показывает, когда клиент на самом деле
    прислал файл, а не когда бот успел его переслать.

    Несколько файлов одного сообщения — несколькими последовательными
    запросами: у всех будет одно и то же `sent_at`, порядок в истории
    определится порядком запросов (seq). Подпись (`text`) можно дать
    каждому файлу или первой загрузке — как удобнее приложению.

    Идемпотентность — по `file_id` (уникален на файл, например
    «id-сообщения-0»): ретрай после потери ответа не создаст второго
    сообщения. Без `file_id` каждый запрос создаёт новое сообщение.
    """
    peer = peer.strip()
    if not peer:
        raise errors.validation_error("Нужен адресат (peer)", field="peer")
    if not re.fullmatch(CHANNEL_PATTERN, channel):
        raise errors.validation_error(
            "Канал — строчные латинские, цифры, '-' и '_'",
            field="channel",
            channel=channel,
        )
    if not (file.filename or "").strip():
        raise errors.validation_error("Файл не выбран", field="file")

    message_time = parse_sent_at(sent_at)
    file_key = (file_id or "").strip()
    client_msg_id = f"{channel}:{peer}:{file_key}" if file_key else None

    # Повтор после потери ответа: файл уже записан, второй раз сохранять не
    # нужно — иначе в заявке оказалось бы два одинаковых сообщения.
    if client_msg_id:
        existing = store.get_source_message(client_msg_id)
        if existing is not None:
            return _duplicate_file_response(existing)

    # Читаем с ограничением: больше предела — сразу 413, без записи мусора
    # на диск и без буфера неограниченного размера в памяти.
    data = file.file.read(MAX_ATTACHMENT_BYTES + 1)
    meta = attachments_service.save_client_file(
        data,
        file.filename or "file",
        file.content_type or "application/octet-stream",
        channel=channel,
        created_at=message_time,
    )

    try:
        result = store.receive_external_message(
            channel,
            peer,
            text,
            sender_name,
            msg_id=file_key or None,
            # Тема заявки, если это её первое сообщение: подпись к файлу
            # либо, когда подписи нет, имя файла.
            subject=meta["filename"][:100] if not text.strip() else "",
            client_name=client_name,
            attachment_ids=[meta["attachment_id"]],
            sent_at=message_time,
        )
    except Exception:
        attachments_service.delete(meta["attachment_id"])
        raise

    if result["duplicate"]:
        # Гонка: параллельный запрос с тем же file_id записался первым.
        attachments_service.delete(meta["attachment_id"])
        return _duplicate_file_response(result["message"])

    if result["message"] is None:
        # Заявка закрыта, пока файл сохранялся: сообщение не записано,
        # файл никому не виден — убираем, чтобы не копить мусор.
        attachments_service.delete(meta["attachment_id"])

    return IntegrationFileResponse(
        created=result["created"],
        duplicate=False,
        ticket=result["ticket"],
        message=result["message"],
        attachment_id=meta["attachment_id"] if result["message"] else "",
    )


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
    «Ответ от {ФИО}, {время}: {текст}» (как в telegram_bot.outbox).

    Сообщение только с файлом (текста нет) — без хвостовых пустых строк:
    подпись к фото «Ответ от Фёдор, 12:33:» выглядит нормально, а
    «…12:33:\\n\\n» — нет.
    """
    text = payload.get("text") or ""
    author = payload.get("author") or "Мастер"
    header = f"Ответ от {author}, {_hhmm(created_at)}:"
    return f"{header}\n\n{text}" if text else header


def _attachments(payload: Dict[str, Any]) -> List[OutgoingAttachment]:
    """Вложения из payload очереди, с метаданными для скачивания.

    Файл, удалиённый, пока сообщение стояло в очереди, пропускается:
    отдавать id, который всегда отвечает 404, — верный путь в повторные
    неудачи доставки до исчерпания попыток.
    """
    result: List[OutgoingAttachment] = []
    for attachment_id in payload.get("attachments") or []:
        meta = attachments_service.get_meta(attachment_id)
        if meta is None:
            logger.warning(
                "Вложение %s из очереди (%s) не найдено — пропускаем",
                attachment_id, payload.get("message_id"),
            )
            continue
        result.append(
            OutgoingAttachment(
                attachment_id=attachment_id,
                kind=meta.get("kind") or "file",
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
