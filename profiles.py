"""Selected-account profile editing and story publication."""
import asyncio
import io
import re
import secrets

from telethon import errors, functions, types
from telethon.sessions import StringSession

from accounts import InputError, account_label, disconnect_after_check, error_text, make_client


ACTIONS = {"photo": "Фото профиля", "story": "Сториз", "username": "Юзернейм",
           "first_name": "Имя", "last_name": "Фамилия", "about": "БИО"}
MAX_MEDIA = 18 * 1024 * 1024


async def update_about(client, text):
    """Verify UserFull.about: UpdateProfile returns User, which has no BIO field."""
    result = await client(functions.account.UpdateProfileRequest(about=text))
    for attempt in range(2):
        try:
            full = await client(functions.users.GetFullUserRequest(types.InputUserSelf()))
            current = getattr(full.full_user, "about", None) or ""
            if current == text:
                return result
            # Allow the updated full profile a moment to become visible before
            # repeating an idempotent write. Never clear BIO or alter names.
            await asyncio.sleep(0.7)
            full = await client(functions.users.GetFullUserRequest(types.InputUserSelf()))
            current = getattr(full.full_user, "about", None) or ""
        except (errors.FloodWaitError, errors.PeerFloodError):
            raise
        except Exception as exc:
            raise InputError("Запрос изменения БИО отправлен, но проверить сохранение не удалось. "
                             "Проверьте описание в Telegram перед повтором. "
                             f"Причина: {type(exc).__name__}") from None
        if current == text:
            return result
        if attempt == 0 and text and not current:
            # Some updates may not yet be reflected for an initially empty BIO.
            # Retry once only while it is still empty; do not overwrite a
            # different nonempty value saved concurrently by another client.
            result = await client(functions.account.UpdateProfileRequest(about=text))
            continue
        raise InputError("Telegram не подтвердил сохранение БИО: прочитанное описание отличается "
                         "от отправленного. Проверьте профиль в Telegram; успех не подтверждён.")


async def apply_change(client, action, value):
    if action == "username":
        return await client(functions.account.UpdateUsernameRequest(value["text"]))
    if action == "about":
        return await update_about(client, value["text"])
    if action in {"first_name", "last_name"}:
        return await client(functions.account.UpdateProfileRequest(**{action: value["text"]}))
    with io.BytesIO(value["data"]) as file:
        file.name = "upload.mp4" if value["kind"] == "video" else "upload.jpg"
        uploaded = await client.upload_file(file)
    if action == "photo":
        return await client(functions.photos.UploadProfilePhotoRequest(file=uploaded))
    if value["kind"] == "photo":
        media = types.InputMediaUploadedPhoto(uploaded)
    else:
        media = types.InputMediaUploadedDocument(uploaded, "video/mp4", [types.DocumentAttributeVideo(
            duration=value["duration"], w=value["width"], h=value["height"], supports_streaming=True)])
    privacy = types.InputPrivacyValueAllowAll() if value["audience"] == "all" else types.InputPrivacyValueAllowContacts()
    return await client(functions.stories.SendStoryRequest(
        peer=types.InputPeerSelf(), media=media, privacy_rules=[privacy], period=86400,
        pinned=False, caption=value.get("caption") or None, random_id=secrets.randbits(63)))


class ProfileEditor:
    def __init__(self, panel, keyboard):
        self.panel = panel
        self.keyboard = keyboard
        self.clear()

    def clear(self):
        self.action = None
        self.selected = set()
        self.value = None
        self.token = None
        self.phase = None

    def require_idle(self):
        if self.panel.runner and self.panel.runner.busy:
            raise InputError("Сначала остановите задачу комментариев, затем измените профиль")

    async def menu(self, message):
        await message.reply_text("Профили аккаунтов\nВыберите, что изменить.", reply_markup=self.keyboard([
            [("📷 Фото профиля", "profile:photo"), ("🎬 Сториз", "profile:story")],
            [("@ Юзернейм", "profile:username"), ("Имя", "profile:first_name")],
            [("Фамилия", "profile:last_name"), ("БИО", "profile:about")],
            [("Обновить имена и @username", "profile:refresh")], [("В меню", "menu")]]))

    async def choose(self, message):
        accounts = self.panel.store.accounts()
        if not accounts:
            raise InputError("Сначала подключите аккаунт")
        rows = [[(("✅ " if a["id"] in self.selected else "▫️ ") + a["label"],
                  f"profile:pick:{a['id']}")] for a in accounts]
        if self.action != "username":
            rows.append([("Выбрать все", "profile:all"), ("Снять выбор", "profile:none")])
        rows += [[("Продолжить", "profile:next")], [("← Профили", "profile:menu")]]
        await message.reply_text(
            f"{ACTIONS[self.action]}\nВыберите аккаунты для этого действия. "
            + ("Юзернейм меняется на одном аккаунте за раз." if self.action == "username" else
               "Можно выбрать несколько или все добавленные аккаунты."), reply_markup=self.keyboard(rows))

    async def callback(self, message, action):
        self.require_idle()
        parts = action.split(":")
        command = parts[1]
        if command in ACTIONS or command == "menu":
            await self.panel.reset()
            if command == "menu":
                await self.menu(message)
                return
            self.action = command
            self.phase = "select"
            self.panel.stage("profile")
            await self.choose(message)
            return
        if command == "refresh":
            await self.panel.reset()
            await self.refresh(message)
            return
        if self.panel.state != "profile" or not self.action:
            raise InputError("Это действие уже завершено. Выберите его заново в разделе «Профили»")
        self.panel.stage("profile")
        if command in {"pick", "all", "none", "next"}:
            if self.phase != "select":
                raise InputError("Выбор уже завершён. Для изменения аккаунтов начните действие заново")
            available = {a["id"] for a in self.panel.store.accounts()}
            if command == "pick":
                account_id = int(parts[2])
                if account_id not in available:
                    raise InputError("Аккаунт удалён или недоступен")
                if self.action == "username":
                    self.selected = set() if account_id in self.selected else {account_id}
                else:
                    self.selected.symmetric_difference_update({account_id})
            elif command == "all" and self.action != "username":
                self.selected = available
            elif command == "none":
                self.selected.clear()
            elif command == "next":
                if not self.selected or not self.selected <= available:
                    raise InputError("Выберите хотя бы один доступный аккаунт")
                self.phase = "input"
                prompts = {
                    "photo": "Отправьте одно фото для аватара, как фотографию через скрепку.",
                    "story": "Отправьте одно фото или MP4-видео до 60 секунд. Можно добавить подпись. "
                             "Сториз будет опубликована на 24 часа. Затем выберите аудиторию.",
                    "username": "Отправьте новый @username. Чтобы убрать обычный username, отправьте -.",
                    "first_name": "Отправьте новое имя, до 64 символов.",
                    "last_name": "Отправьте фамилию до 64 символов или - для очистки.",
                    "about": "Отправьте БИО до 140 символов или - для очистки. "
                             "Допустимую длину для каждого аккаунта проверит Telegram.",
                }
                await message.reply_text(prompts[self.action] + "\nОтмена /cancel",
                                         reply_markup=self.keyboard([[("Отмена", "profile:menu")]]))
                return
            await self.choose(message)
        elif command == "audience":
            if self.action != "story" or self.phase != "audience" or parts[2] not in {"all", "contacts"}:
                raise InputError("Сначала отправьте фото или видео для сториз")
            self.value["audience"] = parts[2]
            await self.confirm(message)
        elif command == "apply":
            if self.phase != "confirm" or len(parts) != 3 or parts[2] != self.token:
                raise InputError("Подтверждение устарело. Начните действие заново")
            await self.execute(message)

    async def content(self, message):
        self.require_idle()
        if self.phase != "input":
            raise InputError("Продолжите кнопками под последним сообщением или нажмите /cancel")
        text = (message.text or "").strip()
        if self.action in {"photo", "story"}:
            if message.media_group_id:
                raise InputError("Отправьте одно фото или видео без альбома")
            attachment = message.photo[-1] if message.photo else message.video
            kind = "photo" if message.photo else "video"
            if not attachment or (self.action == "photo" and kind != "photo"):
                raise InputError("Нужно фото" if self.action == "photo" else "Нужно фото или MP4-видео")
            if not attachment.file_size or attachment.file_size > MAX_MEDIA:
                raise InputError("Вложение должно быть до 18 МБ")
            duration = getattr(attachment, "duration", 0) or 0
            if hasattr(duration, "total_seconds"):
                duration = duration.total_seconds()
            if kind == "video" and (duration > 60 or getattr(attachment, "mime_type", "video/mp4") != "video/mp4"):
                raise InputError("Для сториз отправьте MP4-видео длительностью до 60 секунд")
            caption = message.caption or ""
            if self.action == "story" and len(caption.encode("utf-16-le")) // 2 > 200:
                raise InputError("Подпись сториз должна быть до 200 символов")
            async with asyncio.timeout(40):
                file = await attachment.get_file()
                data = bytes(await file.download_as_bytearray())
            if not data or len(data) > MAX_MEDIA:
                raise InputError("Вложение должно быть от 1 байта до 18 МБ")
            self.value = {"kind": kind, "data": data, "duration": duration,
                          "width": attachment.width, "height": attachment.height, "caption": caption}
            if self.action == "story":
                self.phase = "audience"
                await message.reply_text("Кто сможет видеть сториз? Срок публикации — 24 часа.",
                    reply_markup=self.keyboard([[("Мои контакты", "profile:audience:contacts")],
                                                [("Все", "profile:audience:all")],
                                                [("Отмена", "profile:menu")]]))
                return
        else:
            if not text:
                raise InputError("Отправьте текст")
            if self.action == "username":
                text = "" if text == "-" else text.lstrip("@")
                if text and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", text):
                    raise InputError("Username — 5–32 латинских символа, цифры и _, первая буква латинская")
            else:
                if text == "-" and self.action != "first_name":
                    text = ""
                limit = 140 if self.action == "about" else 64
                if len(text.encode("utf-16-le")) // 2 > limit:
                    raise InputError(f"Длина должна быть до {limit} символов")
            self.value = {"text": text}
        await self.confirm(message)

    async def confirm(self, message):
        self.phase = "confirm"
        self.token = secrets.token_hex(8)
        labels = [a["label"] for a in self.panel.store.accounts() if a["id"] in self.selected]
        description = self.value.get("text", "Фото профиля") or "Очистить поле"
        if self.action == "story":
            audience = "все" if self.value["audience"] == "all" else "мои контакты"
            description = f"{self.value['kind']}, 24 часа, аудитория — {audience}.\n{self.value['caption']}"
        await message.reply_text(
            f"{ACTIONS[self.action]}\nАккаунтов выбрано {len(labels)}\n" + "\n".join(labels)[:1800]
            + f"\n\n{description}\nПрименить?", reply_markup=self.keyboard([
                [("Подтвердить", "profile:apply:" + self.token)], [("Отмена", "profile:menu")]]))

    async def execute(self, message):
        # Consume the confirmation before the first external change.
        self.token = None
        self.phase = "running"
        action, value, selected = self.action, self.value, sorted(self.selected)
        results = []
        for account_id in selected:
            client = None
            changed = False
            try:
                payload = self.panel.store.account(account_id)
                client = make_client(StringSession(payload["session"]), payload["options"])
                async with asyncio.timeout(120):
                    await client.connect()
                    user = await client.get_me()
                    if not user or user.bot or user.id != account_id:
                        raise InputError("Сессия не принадлежит выбранному личному аккаунту")
                    await apply_change(client, action, value)
                    changed = True
                    user = await client.get_me()
                    self.panel.store.save_account(account_id, account_label(user), payload)
                results.append(f"✅ {account_label(user)}")
            except Exception as exc:
                prefix = "Изменение выполнено, обновление списка не удалось" if changed else error_text(exc)
                if not changed and not isinstance(exc, (errors.RPCError, InputError)):
                    prefix += ". Результат неизвестен, проверьте аккаунт перед повтором"
                results.append(f"⚠ {account_id} — {prefix}")
                if isinstance(exc, (errors.FloodWaitError, errors.PeerFloodError)):
                    results.append("Пакет остановлен из-за ограничения Telegram.")
                    break
            finally:
                if client:
                    await disconnect_after_check(client)
        await self.panel.reset()
        for offset in range(0, len(results), 12):
            await message.reply_text("Результат\n" + "\n".join(results[offset:offset + 12])[:3800])
        await self.menu(message)

    async def refresh(self, message):
        results = []
        for account in self.panel.store.accounts():
            client = None
            try:
                payload = self.panel.store.account(account["id"])
                client = make_client(StringSession(payload["session"]), payload["options"])
                async with asyncio.timeout(35):
                    await client.connect()
                    user = await client.get_me()
                    if not user or user.bot or user.id != account["id"]:
                        raise InputError("Не удалось подтвердить аккаунт")
                    self.panel.store.save_account(user.id, account_label(user), payload)
                results.append("✅ " + account_label(user))
            except Exception as exc:
                results.append(f"⚠ {account['id']} — {error_text(exc)}")
                if isinstance(exc, (errors.FloodWaitError, errors.PeerFloodError)):
                    break
            finally:
                if client:
                    await disconnect_after_check(client)
        for offset in range(0, len(results), 12):
            await message.reply_text("Обновление списка\n" + "\n".join(results[offset:offset + 12])[:3800])
        await self.menu(message)
