"""Telegram control panel with separate private workspaces for every user."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from dotenv import load_dotenv
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (Application, BaseUpdateProcessor, CallbackQueryHandler,
                          CommandHandler, MessageHandler, filters)
from telethon import errors
from telethon.sessions import StringSession

from accounts import (InputError, api_options, error_text, from_key, from_sqlite,
                      from_tdata, make_client, parse_json, validate, disconnect_after_check)
from delivery import parse_targets, report_csv
from comments import MODES, Runner, prepare
from tasks import JobManager
from storage import Store
from profiles import ProfileEditor

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 18 * 1024 * 1024
PREVIEW_TIMEOUT = 120
LOCAL_TIMEZONE = timezone(timedelta(hours=7))


def start_time_label(timestamp):
    return datetime.fromtimestamp(timestamp, LOCAL_TIMEZONE).strftime("%d.%m.%Y %H:%M:%S") + " (Новосибирск, UTC+7)"


def log_panel_error(update, error, operation=None):
    if operation is None:
        operation = "polling/background"
        if update is not None:
            query = getattr(update, "callback_query", None)
            if query:
                action = str(query.data).split(":", 1)[0]
                actions = {"profile", "menu", "settings", "timing", "modes", "mode", "setting", "set", "custom",
                           "help", "add", "accounts", "toggle", "delete", "remove", "import", "message",
                           "targets", "preview", "run", "resume", "status", "stop", "journal",
                           "new_task", "stop_job", "stop_all"}
                operation = "callback/" + (action if action in actions else "unknown")
            else:
                operation = "message"
    detail = type(error).__name__
    if isinstance(error, NetworkError):
        detail = str(error)
        for name in ("BOT_TOKEN", "TELEGRAM_API_HASH", "ENCRYPTION_KEY"):
            secret = os.environ.get(name)
            if secret:
                detail = detail.replace(secret, "[secret]")
        detail = re.sub(r"https?://\S+", "[URL]", detail)
        detail = re.sub(r"\b[0-9]{5,}:[A-Za-z0-9_-]+", "[token]", detail)
        detail = re.sub(r"\b[a-fA-F0-9]{32,}\b", "[key]", detail)
        detail = re.sub(r"\b[A-Za-z0-9_-]{40,}={0,2}", "[identifier]", detail)
        detail = re.sub(r"\+?[0-9]{8,15}", "[number]", detail)
        detail = " ".join(detail.split())[:350]
    cause = error.__cause__
    logging.getLogger("panel").error("Handler failed: %s | operation=%s | reason=%s | cause=%s",
                                     type(error).__name__, operation, detail,
                                     type(cause).__name__ if cause else "none")


def keyboard(rows):
    result = []
    for row in rows:
        buttons = []
        for label, value in row:
            style = ("success" if value.startswith(("run:", "resume:", "profile:apply:")) or value == "preview" else
                     "danger" if value in {"stop", "stop_all"} or value.startswith(("delete:", "remove:", "stop_job:")) else
                     None if value in {"menu", "settings", "help"} else "primary")
            buttons.append(Button(label, callback_data=value, style=style))
        result.append(buttons)
    return Keyboard(result)


MENU = keyboard([
    [("➕ Новая задача", "new_task"), ("🗂 Мои задачи", "status")],
    [("1 · Аккаунты", "accounts"), ("➕ Подключить", "add")],
    [("2 · Комментарий", "message"), ("3 · Каналы", "targets")],
    [("4 · Режим и настройки", "settings")],
    [("5 · Проверить и запустить", "preview")],
    [("📊 Статус и отчёты", "status"), ("⏹ Стоп", "stop")],
    [("📷 Фото", "profile:photo"), ("🎬 Сториз", "profile:story")],
    [("👤 Профили · имя, @username, БИО", "profile:menu")],
    [("❔ Справка", "help")],
])

SETTING_INFO = {
    "post_count": ("Последних постов на канал", 1, 100, [1, 2, 3, 5, 10]),
    "delay": ("Пауза между комментариями (секунды)", 1, 86400, [1, 10, 30, 60]),
    "poll_seconds": ("Проверять новые посты каждые (секунды)", 10, 86400, [10, 30, 60, 300]),
}

HELP_TEXT = {
    "account": "АККАУНТЫ\nДобавить аккаунт → JSON → отправьте JSON файлом → следующим сообщением .session "
               "того же аккаунта. Между файлами не начинайте подключение заново.\n"
               "В разделе «Аккаунты» ✅ означает участие. Каждый выбранный аккаунт комментирует выбранные посты.",
    "message": "КОММЕНТАРИЙ\nНажмите «Комментарий» и отправьте текст либо одно фото/видео с подписью. "
               "Файл до 18 МБ, подпись до 1024 символов. Обычный текст заменяет вложение. Альбомы не поддерживаются.",
    "targets": "КАНАЛЫ\nНажмите «Каналы» и отправьте ссылки по одной на строку. "
               "Можно addlist с каналами, одинаковые каналы объединяются.\n"
               "Поддерживаются @username, t.me/username, t.me/+приглашение и t.me/addlist/папка.\n"
               "Для закрытого канала аккаунт должен заранее иметь доступ к публикациям. "
               "В связанный чат обсуждений бот попробует вступить при запуске. "
               "Если требуется одобрение администратора, пост будет пропущен с причиной в отчёте.",
    "settings": "РЕЖИМЫ\nПоследний пост — один последний пост каждого канала.\n"
                "Несколько последних — выбранное число последних публикаций каждого канала.\n"
                "Следить за новыми — новые публикации после запуска наблюдения. "
                "После перезапуска и продолжения учитываются посты за время простоя.\n"
                "Пауза между комментариями и частота проверки задаются отдельными кнопками. "
                "Новый режим применяется при создании нового плана.",
    "report": "ЗАПУСК И ОТЧЁТ\n«Проверить и запустить» собирает план без отправок и вступлений. "
              "Проверьте список и нажмите «Запустить сейчас» или «Запустить позже». "
              "Таймер — 15, 30 минут или своё число минут до 7 дней. "
              "Сохранённый таймер восстанавливается после перезапуска, просроченный запустится при включении. "
              "Можно сохранить несколько независимых задач со своими аккаунтами, каналами, сообщением и таймером. "
              "После сохранения нажмите «Новая задача» для следующей настройки. "
              "Задачи на разных аккаунтах работают одновременно; при совпадении аккаунтов следующая ждёт "
              "завершения предыдущей. У наблюдения за новыми постами нет автоматического завершения. "
              "Отмена одной задачи — в «Мои задачи». /stop предлагает выбрать задачу или остановить все.\n"
              "Все выбранные аккаунты выполняют задачу параллельно, пауза между комментариями у каждого своя. "
              "После изменения настроек создайте новый план. Таймер запускает сохранённый план, "
              "в режиме последних постов это публикации, выбранные при проверке. "
              "В режиме новых постов наблюдение начинается в момент срабатывания таймера.\n"
              "Ошибка отдельного поста не останавливает остальные. В конце придут итог и CSV с названиями, "
              "ссылками и причинами ошибок.\nsent — отправлено; failed — не отправлено; "
              "pending — нет подтверждения, проверьте вручную; skipped — пост уже обработан.\n"
              "Один аккаунт оставляет один комментарий под постом, включая повторные запуски. "
              "После неопределённого сетевого сбоя автоматического повторения нет.\n"
              "FloodWait: бот ждёт указанное Telegram время на том же аккаунте. "
              "Общее ограничение аккаунта PeerFlood может прервать задачу. Остановка: «Стоп» или /stop.",
    "profiles": "ПРОФИЛИ И СТОРИЗ\n«Фото» или «Сториз» → выберите аккаунты → «Продолжить» → "
                "отправьте файл → подтвердите. Для сториз можно фото или MP4-видео до 60 секунд, до 18 МБ. "
                "Аудитория выбирается отдельно, срок — 24 часа.\n"
                "«Профили» позволяет изменить имя, фамилию и БИО выбранных или всех аккаунтов. "
                "Username меняется по одному аккаунту, поскольку он уникален. «-» очищает username, фамилию или БИО.\n"
                "Кнопка «Обновить @username» получает актуальные имена и username ранее добавленных аккаунтов. "
                "Выбор аккаунтов для профиля отдельный от выбора для комментариев. "
                "Перед редактированием остановите задачу комментариев. Отмена /cancel.",
}

IMPORT_MENU = keyboard([
    [("Номер телефона", "import:phone"), ("JSON", "import:json")],
    [(".session Telethon", "import:telethon"), (".session Pyrogram", "import:pyrogram")],
    [("Auth Key + DC ID", "import:key"), ("StringSession Telethon", "import:string")],
    [("TData ZIP", "import:tdata")],
    [("В меню", "menu")],
])


def allowed(update, owner):
    return (update.effective_user is not None and update.effective_user.id == owner
            and update.effective_chat is not None and update.effective_chat.type == "private")


class Panel:
    def __init__(self, store, owner, default_api_id, default_api_hash):
        self.store = store
        self.owner = owner
        self.default_api_id = default_api_id
        self.default_api_hash = default_api_hash
        self.state = None
        self.meta = {}
        self.client = None
        self.phone = None
        self.code_hash = None
        self.upload = None
        self.expires = 0
        self.runner = None
        self.expiry_task = None
        self.profile_editor = ProfileEditor(self, keyboard)

    def options(self):
        return api_options(self.meta, self.default_api_id, self.default_api_hash)

    async def reset(self):
        if self.client:
            await self.client.disconnect()
        self.client = None
        self.state = None
        self.meta = {}
        self.phone = self.code_hash = self.upload = None
        self.profile_editor.clear()

    def stage(self, value):
        self.state = value
        self.expires = time.monotonic() + 600

    async def post_init(self, app):
        async def notify(text):
            await app.bot.send_message(self.owner, text)
        async def reporter(job_id):
            file = io.BytesIO(report_csv(self.store, job_id))
            file.name = f"report-{job_id}.csv"
            await app.bot.send_document(self.owner, file, caption="Отчёт: чаты, статусы и причины ошибок.")
        self.runner = JobManager(self.store, notify, reporter)
        for scheduled in self.store.all_scheduled():
            self.runner.schedule(scheduled["id"], scheduled["start_at"])
        self.expiry_task = asyncio.create_task(self.expire())

    async def expire(self):
        while True:
            await asyncio.sleep(30)
            if (self.state and time.monotonic() > self.expires
                    and self.profile_editor.phase != "running"):
                await self.reset()

    async def post_stop(self, app):
        if self.expiry_task:
            self.expiry_task.cancel()
            await asyncio.gather(self.expiry_task, return_exceptions=True)
        if self.runner:
            await self.runner.shutdown()
        await self.reset()

    async def post_shutdown(self, app):
        self.store.close()

    async def delete_secret(self, message):
        try:
            await message.delete()
        except Exception:
            pass

    async def start(self, update, context):
        if not allowed(update, self.owner):
            if update.effective_chat.type == "private":
                await update.message.reply_text(
                    f"Ваш Telegram ID: {update.effective_user.id}. Доступ к панели закрыт.")
            return
        await self.reset()
        await update.message.reply_text(self.menu_text(), reply_markup=MENU)

    def menu_text(self):
        settings = self.store.settings()
        selected = sum(bool(a["selected"]) for a in self.store.accounts())
        ready = bool(settings["message"].strip() or settings.get("media"))
        return ("Комментарии под постами каналов\n\n"
                f"1. Выбрано аккаунтов: {selected}\n"
                f"2. Сообщение: {'✅ сохранено' if ready else 'нужно добавить'}\n"
                f"3. Ссылок на каналы/папки: {len(settings['targets'])}\n"
                f"4. Режим — {MODES[settings['mode']]}. Пауза {settings['delay']} сек.\n\n"
                "Выбранные аккаунты работают параллельно, пауза соблюдается для каждого отдельно.\n"
                "Настройки ниже относятся к следующей задаче. Сохранённые планы и таймеры не меняются.\n"
                "Нажмите нужный шаг, чтобы изменить его. Затем «Проверить и запустить».\n"
                "Используйте в обсуждениях, где разрешены ваши комментарии.")

    async def settings_menu(self, message):
        settings = self.store.settings()
        await message.reply_text(
            "Режим и настройки\nВыберите параметр, который хотите изменить.\n"
            "Изменения действуют для новых планов.", reply_markup=keyboard([
                [(f"🔀 Режим — {MODES[settings['mode']]}", "modes")],
                [(f"📰 Последних постов: {settings['post_count']}", "setting:post_count")],
                [(f"⏱ Между комментариями: {settings['delay']} сек.", "setting:delay")],
                [(f"🔎 Проверять новые каждые {settings['poll_seconds']} сек.", "setting:poll_seconds")],
                [("❔ Что означают параметры", "help:settings"), ("В меню", "menu")]]))

    async def setting_choices(self, message, field):
        if field not in SETTING_INFO:
            raise InputError("Неизвестный параметр")
        title, minimum, maximum, values = SETTING_INFO[field]
        rows = []
        for offset in range(0, len(values), 3):
            rows.append([(str(v) + (" сек." if field != "post_count" else ""), f"set:{field}:{v}")
                         for v in values[offset:offset + 3]])
        rows += [[("✏️ Своё число", f"custom:{field}")], [("← Настройки", "settings")]]
        await message.reply_text(
            f"{title}\nСейчас: {self.store.settings()[field]}. Выберите значение или введите своё.\n"
            f"Допустимо: {minimum}–{maximum}.", reply_markup=keyboard(rows))

    def set_number(self, field, text):
        if field not in SETTING_INFO or not re.fullmatch(r"[0-9]{1,8}", text):
            raise InputError("Нужно целое число")
        _, minimum, maximum, _ = SETTING_INFO[field]
        number = int(text)
        if not minimum <= number <= maximum:
            raise InputError(f"Укажите число от {minimum} до {maximum}")
        settings = self.store.settings()
        settings[field] = number
        self.store.set_settings(settings)

    async def help(self, update, context):
        if allowed(update, self.owner):
            await self.help_menu(update.effective_message)

    async def help_menu(self, message, topic=None):
        text = HELP_TEXT.get(topic, "Справка\nНастройте шаги 1–4, затем проверьте план и запустите его. "
                             "Ваши аккаунты и задачи видны только вам.\nВыберите тему:")
        await message.reply_text(text, reply_markup=keyboard([
            [("Аккаунты: JSON → .session", "help:account")],
            [("Комментарий", "help:message"), ("Каналы", "help:targets")],
            [("Режимы и паузы", "help:settings"), ("Запуск и отчёт", "help:report")],
            [("Профили, фото и сториз", "help:profiles")],
            [("В меню", "menu")]]))

    async def identify(self, update, context):
        if update.effective_chat.type == "private":
            await update.message.reply_text(f"Ваш Telegram ID: {update.effective_user.id}")

    async def cancel(self, update, context):
        if allowed(update, self.owner):
            await self.reset()
            await update.message.reply_text("Ввод отменён.", reply_markup=MENU)

    async def stop(self, update, context):
        if allowed(update, self.owner):
            if isinstance(self.runner, JobManager):
                active = self.runner.active_jobs
                if not active:
                    await update.effective_message.reply_text("Активных задач и таймеров нет.", reply_markup=MENU)
                elif len(active) == 1:
                    ident = next(iter(active))
                    self.runner.cancel(ident)
                    await update.effective_message.reply_text(f"Останавливаю задачу {ident} или отменяю её таймер.", reply_markup=MENU)
                else:
                    await update.effective_message.reply_text("Какую задачу остановить? Остальные продолжат работу.",
                        reply_markup=keyboard([[(f"Остановить {ident}", f"stop_job:{ident}")] for ident in active]
                                              + [[("Остановить ВСЕ", "stop_all"), ("В меню", "menu")]]))
                return
            if self.runner.busy:
                self.runner.stop.set()
                text = "Останавливаю задачу или отменяю таймер."
            else:
                text = "Активной задачи нет."
            await update.effective_message.reply_text(text, reply_markup=MENU)

    async def status(self, update, context):
        if allowed(update, self.owner):
            jobs = self.store.jobs()
            labels = {"draft": "план готов", "running": "выполняется", "done": "завершена",
                      "queued": "ожидает освобождения аккаунта",
                      "scheduled": "ожидает запуска по таймеру",
                      "stopped": "остановлена", "error": "прервана", "interrupted": "нужно продолжить после перезапуска"}
            if not jobs:
                await update.effective_message.reply_text("Задач пока нет.", reply_markup=MENU)
            names = {a['id']: a['label'] for a in self.store.accounts()}
            for offset in range(0, len(jobs), 5):
                lines, buttons = [], []
                for j in jobs[offset:offset+5]:
                    snapshot = self.store.job(j['id'])['snapshot']
                    accounts = ', '.join(names.get(a['account_id'], str(a['account_id'])) for a in snapshot.get('accounts', []))
                    lines.append(f"{j['id']} — {labels.get(j['state'], j['state'])}\n"
                                 f"Аккаунты: {accounts[:350]}\nСсылок в задаче: {len(snapshot.get('targets', []))}\n{j['detail'][:220]}")
                    row = [(f"Отчёт {j['id']}", f"journal:{j['id']}")]
                    if j['state'] in {'running', 'scheduled', 'queued'}:
                        row.append(("Остановить", f"stop_job:{j['id']}"))
                    elif j['state'] in {'interrupted', 'stopped', 'error'}:
                        row.append(("Продолжить", f"resume:{j['id']}"))
                    buttons.append(row)
                buttons.append([("Новая задача", "new_task"), ("В меню", "menu")])
                await update.effective_message.reply_text("Мои задачи:\n\n" + '\n\n'.join(lines), reply_markup=keyboard(buttons))

    async def account_menu(self, message):
        accounts = self.store.accounts()
        rows = []
        for account in accounts:
            mark = "✅" if account["selected"] else "▫️"
            rows.append([(f"{mark} {account['label']}", f"toggle:{account['id']}"),
                         ("Удалить", f"delete:{account['id']}")])
        rows += [[("Добавить", "add"), ("Обновить @username", "profile:refresh")],
                 [("Редактировать профили", "profile:menu"), ("В меню", "menu")]]
        await message.reply_text(
            "Выберите аккаунты для рассылки. ✅ — выбран.\n"
            "Если выбрано несколько, каждый оставит комментарий под выбранными постами.",
            reply_markup=keyboard(rows))

    async def callback(self, update, context):
        query = update.callback_query
        if not allowed(update, self.owner):
            await query.answer("Нет доступа", show_alert=True)
            return
        try:
            await query.answer()
        except (NetworkError, BadRequest) as exc:
            log_panel_error(update, exc, "answerCallbackQuery")
        action = query.data
        message = query.message
        try:
            if action == "new_task":
                await self.reset()
                self.store.reset_draft()
                await message.reply_text("Начата настройка новой задачи. Выберите аккаунты, сообщение и каналы. "
                                         "Сохранённые задачи и их таймеры продолжают работать.", reply_markup=MENU)
            elif action.startswith("stop_job:"):
                ident = action.split(':')[1]
                self.runner.cancel(ident)
                await message.reply_text(f"Останавливаю задачу {ident}. Остальные задачи продолжают работать.", reply_markup=MENU)
            elif action == "stop_all":
                self.runner.cancel_all()
                await message.reply_text("Останавливаю все задачи и отменяю все таймеры.", reply_markup=MENU)
            elif action.startswith("profile:"):
                await self.profile_editor.callback(message, action)
            elif action.startswith("timer:"):
                job_id = action.split(":")[1]
                if self.store.job(job_id)["state"] != "draft":
                    raise InputError("Для таймера нужен новый план")
                await self.reset()
                await message.reply_text("Когда начать задачу?", reply_markup=keyboard([
                    [("Через 15 минут", f"schedule:{job_id}:15"), ("Через 30 минут", f"schedule:{job_id}:30")],
                    [("Через 60 минут", f"schedule:{job_id}:60"), ("Через 120 минут", f"schedule:{job_id}:120")],
                    [("Свой интервал", f"schedule:{job_id}:custom")], [("В меню", "menu")]]))
            elif action.startswith("schedule:"):
                _, job_id, minutes = action.split(":")
                if self.store.job(job_id)["state"] != "draft":
                    raise InputError("Для таймера нужен новый план")
                if minutes == "custom":
                    await self.reset()
                    self.stage("schedule:" + job_id)
                    await message.reply_text("Через сколько минут запустить? Введите целое число от 1 до 10080 "
                                             "(до 7 дней). Отмена /cancel")
                else:
                    await self.set_timer(message, job_id, minutes)
            elif action == "menu":
                await self.reset()
                await message.reply_text(self.menu_text(), reply_markup=MENU)
            elif action in {"settings", "timing"}:
                await self.reset()
                await self.settings_menu(message)
            elif action == "modes":
                await self.reset()
                current = self.store.settings()["mode"]
                rows = [[(("✅ " if current == mode else "") + title, "mode:" + mode)]
                        for mode, title in MODES.items()]
                rows.append([("← Настройки", "settings")])
                await message.reply_text("Выберите режим комментирования.", reply_markup=keyboard(rows))
            elif action.startswith("mode:"):
                mode = action.split(":")[1]
                if mode not in MODES:
                    raise InputError("Неизвестный режим")
                settings = self.store.settings()
                settings["mode"] = mode
                self.store.set_settings(settings)
                await self.reset()
                await self.settings_menu(message)
            elif action.startswith("setting:"):
                await self.reset()
                await self.setting_choices(message, action.split(":")[1])
            elif action.startswith("set:"):
                _, field, value = action.split(":")
                self.set_number(field, value)
                await self.reset()
                await self.settings_menu(message)
            elif action.startswith("custom:"):
                field = action.split(":")[1]
                if field not in SETTING_INFO:
                    raise InputError("Неизвестный параметр")
                await self.reset()
                self.stage("setting:" + field)
                await message.reply_text(SETTING_INFO[field][0] + ": пришлите число.",
                                         reply_markup=keyboard([[("← Настройки", "settings")]]))
            elif action == "help" or action.startswith("help:"):
                await self.reset()
                await self.help_menu(message, action.split(":")[1] if ":" in action else None)
            elif action == "add":
                await self.reset()
                await message.reply_text("Выберите способ подключения своего аккаунта:", reply_markup=IMPORT_MENU)
            elif action == "accounts":
                await self.account_menu(message)
            elif action.startswith("toggle:"):
                self.store.toggle(int(action.split(":")[1]))
                await self.account_menu(message)
            elif action.startswith("delete:"):
                account_id = int(action.split(":")[1])
                if ((isinstance(self.runner, JobManager) and self.runner.uses_account(account_id))
                        or (not isinstance(self.runner, JobManager) and self.runner.busy)):
                    raise InputError("Аккаунт используется сохранённой активной задачей или таймером. Сначала остановите эту задачу")
                await message.reply_text("Удалить аккаунт из панели? Вход в Telegram не будет отозван.",
                    reply_markup=keyboard([[("Удалить", f"remove:{account_id}"), ("Отмена", "accounts")]]))
            elif action.startswith("remove:"):
                account_id = int(action.split(":")[1])
                if ((isinstance(self.runner, JobManager) and self.runner.uses_account(account_id))
                        or (not isinstance(self.runner, JobManager) and self.runner.busy)):
                    raise InputError("Сначала остановите задачи и таймеры этого аккаунта")
                self.store.delete_account(account_id)
                await self.account_menu(message)
            elif action.startswith("import:"):
                await self.reset()
                kind = action.split(":")[1]
                self.stage(kind)
                prompts = {
                    "phone": "Пришлите номер своего аккаунта в международном формате: +7...",
                    "json": "Пришлите JSON файлом. Если в нём только параметры приложения, затем понадобится .session или вход по номеру.",
                    "telethon": "Пришлите файл .session Telethon. Остановите другие программы, использующие эту сессию.",
                    "pyrogram": "Пришлите файл .session Pyrogram (production, личный аккаунт).",
                    "string": "Пришлите полную StringSession Telethon текстом.",
                    "tdata": "Пришлите ZIP с одной папкой TData (один аккаунт). До 18 МБ.",
                    "key": 'Пришлите JSON текстом с полным ключом:\n'
                           '{"dc_id": 1, "auth_key": "512 HEX-символов", "user_id": 123456789}\n'
                           'user_id необязателен. Номер телефона для входа по ключу не нужен.',
                }
                await message.reply_text(prompts[kind] + "\nОтмена: /cancel")
            elif action in {"message", "targets"}:
                await self.reset()
                self.stage(action)
                prompts = {
                    "message": "Пришлите текст комментария (до 4096 символов) либо одно фото/видео с подписью "
                               "(до 1024 символов). Фото/видео — до 18 МБ. Без форматирования.",
                    "targets": "Пришлите ссылки на каналы по одной на строку. Можно .txt файлом или addlist с каналами.\n"
                               "https://t.me/your_channel\n"
                               "В связанный чат обсуждений аккаунт вступит при запуске, если Telegram разрешает. "
                               "Заявки на вступление требуют одобрения администратора.",
                    "timing": "Пришлите два целых числа через пробел:\n"
                              "пауза между действиями, пауза между циклами (секунды).\n"
                              "Пример: 30 0 — один цикл. 30 3600 — повторять через час после завершения цикла.\n"
                              "Пауза между действиями не менее 1 сек.",
                }
                await message.reply_text(prompts[action] + "\nОтмена: /cancel",
                                         reply_markup=keyboard([[("← В меню", "menu")]]))
            elif action == "preview":
                await self.reset()
                if isinstance(self.runner, JobManager):
                    accounts = [a['id'] for a in self.store.accounts() if a['selected']]
                    async with self.runner.preview_accounts(accounts):
                        await self.preview(message)
                else:
                    await self.preview(message)
            elif action.startswith(("run:", "resume:")):
                job_id = action.split(":")[1]
                job = self.store.job(job_id)
                if action.startswith("run:") and job["state"] != "draft":
                    raise InputError("Этот план уже запускался. Используйте статус или создайте новый")
                self.runner.launch(job_id)
                await message.reply_text(f"Задача {job_id} запущена. Остановка: /stop")
            elif action == "status":
                await self.status(update, context)
            elif action == "stop":
                await self.stop(update, context)
            elif action == "journal":
                await self.journal(message)
            elif action.startswith("journal:"):
                await self.journal(message, action.split(":")[1])
        except Exception as exc:
            await message.reply_text(error_text(exc), reply_markup=MENU)

    async def begin_phone(self, phone, message):
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
            raise InputError("Номер нужен в формате +код_страны_номер, без пробелов")
        self.client = make_client(StringSession(), self.options())
        await self.client.connect()
        sent = await self.client.send_code_request(phone)
        self.phone, self.code_hash = phone, sent.phone_code_hash
        self.stage("code")
        await message.reply_text("Запрос кода принят Telegram. Тип доставки: " + type(sent.type).__name__ +
                                 ".\nПришлите полученный код. Отмена: /cancel")

    async def finish(self, client, message, options=None, expected=None):
        user_id, label, payload = await validate(client, options, expected)
        self.store.save_account(user_id, label, payload)
        await self.reset()
        await message.reply_text(f"Подключён аккаунт: {label}", reply_markup=MENU)

    async def load_json(self, meta, message):
        self.meta = meta
        options = self.options()
        expected = meta.get("user_id") or meta.get("id")
        session = meta.get("session_string") or meta.get("string_session")
        key = meta.get("auth_key") or meta.get("auth_key_hex")
        if session:
            await self.finish(make_client(StringSession(session), options), message, options, expected)
        elif key:
            client = await from_key(key, meta["dc_id"], options)
            await self.finish(client, message, options, expected)
        else:
            self.stage("json_next")
            await message.reply_text("Параметры приложения прочитаны. В JSON нет ключа авторизации.\n"
                                     "Теперь пришлите .session (Telethon/Pyrogram) либо номер телефона для входа.")

    async def content(self, update, context):
        if not allowed(update, self.owner):
            return
        message = update.message
        if not self.state:
            await message.reply_text("Выберите действие в меню.", reply_markup=MENU)
            return
        if time.monotonic() > self.expires:
            await self.reset()
            await message.reply_text("Время ввода истекло. Начните заново.", reply_markup=MENU)
            return
        stage = self.state
        text = message.text or ""
        data = None
        try:
            if stage.startswith("schedule:"):
                await self.set_timer(message, stage.split(":")[1], text.strip())
                return
            if stage == "profile":
                await self.profile_editor.content(message)
                return
            if message.document and stage != "message":
                if not message.document.file_size or message.document.file_size > MAX_UPLOAD:
                    raise InputError("Размер файла должен быть от 1 байта до 18 МБ")
                if stage in {"telethon", "pyrogram", "json_next"}:
                    self.stage(stage)
                    await message.reply_text("Получил .session. Скачиваю файл и проверяю вход в Telegram.")
                    try:
                        async with asyncio.timeout(30):
                            file = await message.document.get_file()
                            data = bytes(await file.download_as_bytearray())
                    except (TimeoutError, TimedOut):
                        raise InputError("Не удалось скачать файл .session из Telegram за отведённое время. Пришлите файл ещё раз.") from None
                else:
                    file = await message.document.get_file()
                    data = bytes(await file.download_as_bytearray())
                if len(data) > MAX_UPLOAD:
                    raise InputError("Файл слишком большой")
            if stage not in {"message", "targets", "timing"} and not stage.startswith("setting:"):
                await self.delete_secret(message)
            if stage.startswith("setting:"):
                self.set_number(stage.split(":")[1], text.strip())
                await self.reset()
                await self.settings_menu(message)
            elif stage == "message":
                photo = message.photo[-1] if message.photo else None
                video = message.video
                document = message.document
                attachment = photo or video
                kind = "photo" if photo else "video" if video else None
                if not attachment and document:
                    mime = document.mime_type or ""
                    if mime in {"image/jpeg", "image/png"}:
                        attachment, kind = document, "photo"
                    elif mime.startswith("video/"):
                        attachment, kind = document, "video"
                if message.media_group_id:
                    raise InputError("Пришлите одно фото или одно видео с подписью, без альбома")
                if attachment:
                    text = message.caption or ""
                    if len(text.encode("utf-16-le")) // 2 > 1024:
                        raise InputError("Подпись к фото/видео должна быть до 1024 символов Telegram")
                    if not attachment.file_size or attachment.file_size > MAX_UPLOAD:
                        raise InputError("Фото/видео должно быть размером до 18 МБ")
                elif not text.strip() or len(text.encode("utf-16-le")) // 2 > 4096:
                    raise InputError("Пришлите текст до 4096 символов либо фото/видео с подписью")
                settings = self.store.settings()
                settings["message"] = text
                settings["media"] = None
                if attachment:
                    file = await attachment.get_file()
                    data = bytes(await file.download_as_bytearray())
                    if len(data) > MAX_UPLOAD:
                        raise InputError("Фото/видео должно быть размером до 18 МБ")
                    suffix = Path(getattr(attachment, "file_name", "") or "").suffix.lower()
                    settings["media"] = {
                        "id": self.store.save_media(data), "kind": kind,
                        "name": "attachment" + (suffix or (".jpg" if kind == "photo" else ".mp4")),
                        "mime_type": getattr(attachment, "mime_type", None),
                        "width": getattr(attachment, "width", 0),
                        "height": getattr(attachment, "height", 0),
                        "duration": getattr(attachment, "duration", 0),
                    }
                self.store.set_settings(settings)
                await self.reset()
                await message.reply_text("Сообщение с вложением сохранено." if attachment else "Текст сохранён.",
                                         reply_markup=MENU)
            elif stage == "targets":
                targets = parse_targets(data.decode("utf-8-sig") if data else text)
                settings = self.store.settings()
                settings["targets"] = targets
                self.store.set_settings(settings)
                await self.reset()
                await message.reply_text(f"Сохранено исходных ссылок: {len(targets)}", reply_markup=MENU)
            elif stage in {"phone", "json_next"} and data is None:
                await self.begin_phone(text.strip(), message)
            elif stage == "code":
                if not re.fullmatch(r"[0-9]{4,8}", text.strip()):
                    raise InputError("Пришлите код цифрами")
                try:
                    await self.client.sign_in(self.phone, text.strip(), phone_code_hash=self.code_hash)
                except errors.SessionPasswordNeededError:
                    self.stage("password")
                    await message.reply_text("У аккаунта включена 2FA. Пришлите пароль. Отмена: /cancel")
                    return
                await self.finish(self.client, message, self.options())
            elif stage == "password":
                await self.client.sign_in(password=text)
                await self.finish(self.client, message, self.options())
            elif stage in {"json", "key"}:
                await self.load_json(parse_json(data if data is not None else text), message)
            elif stage == "string":
                options = self.options()
                await self.finish(make_client(StringSession(text.strip()), options), message, options)
            elif stage in {"telethon", "pyrogram", "json_next"}:
                if data is None:
                    raise InputError("Пришлите .session файлом")
                options = self.options()
                client = await from_sqlite(data, stage, options)
                await self.finish(client, message, options, self.meta.get("id") or self.meta.get("user_id"))
            elif stage == "tdata":
                if data is None:
                    raise InputError("Пришлите ZIP файлом")
                self.upload = data
                self.stage("tdata_password")
                await message.reply_text("Пришлите локальный пароль TData. Если пароля нет — отправьте один символ: -")
            elif stage == "tdata_password":
                client = await from_tdata(self.upload, "" if text == "-" else text)
                await self.finish(client, message)
            else:
                raise InputError("Неподходящий тип сообщения")
        except Exception as exc:
            retry = isinstance(exc, (errors.PhoneCodeInvalidError, errors.PasswordHashInvalidError, InputError))
            if not retry:
                await self.reset()
            await message.reply_text(error_text(exc) + "\nОтмена: /cancel", reply_markup=MENU if not retry else None)

    async def set_timer(self, message, job_id, minutes):
        if not re.fullmatch(r"[0-9]{1,5}", minutes) or not 1 <= int(minutes) <= 10080:
            raise InputError("Введите число минут от 1 до 10080")
        start_at = time.time() + int(minutes) * 60
        self.runner.schedule(job_id, start_at)
        self.store.state(job_id, "scheduled", "Запуск " + start_time_label(start_at))
        await self.reset()
        await message.reply_text(f"Таймер {job_id} установлен.\nЗапуск {start_time_label(start_at)}.\n"
                                 "Можно нажать «Новая задача» и настроить другой аккаунт, список и время. "
                                 "Этот таймер и план не изменятся. Отмена — в «Мои задачи».", reply_markup=MENU)

    async def preview_request(self, operation, message):
        while True:
            try:
                return await operation()
            except errors.FloodWaitError as exc:
                seconds = max(1, int(exc.seconds)) + 1
                try:
                    await message.reply_text(f"Telegram требует паузу. Жду {seconds} сек. "
                                             "и продолжу проверку с текущего запроса.")
                except NetworkError as notice_error:
                    log_panel_error(None, notice_error, "previewFloodNotice")
                await asyncio.sleep(seconds)

    async def preview(self, message):
        settings = self.store.settings()
        accounts = [a for a in self.store.accounts() if a["selected"]]
        if not accounts or not (settings["message"].strip() or settings.get("media")) or not settings["targets"]:
            raise InputError("Нужны выбранный аккаунт, текст сообщения и ссылки")
        await message.reply_text("Проверяю ссылки и собираю план. Вступлений и отправок пока нет.")
        async def request(operation):
            return await self.preview_request(operation, message)
        snapshot = {**settings, "accounts": []}
        lines = []
        total, joins, issue_count = 0, 0, 0
        for account in accounts:
            client = None
            issues = []
            items = []
            try:
                payload = self.store.account(account["id"])
                client = make_client(StringSession(payload["session"]), payload["options"])
                async with asyncio.timeout(35):
                    await client.connect()
                    if not await request(client.is_user_authorized):
                        raise InputError(f"Аккаунт {account['id']}: сессия отозвана")
                try:
                    async with asyncio.timeout(PREVIEW_TIMEOUT):
                        await prepare(client, settings["targets"], issues, prepared=items,
                                      mode=settings["mode"], post_count=settings["post_count"], rpc=request)
                except TimeoutError:
                    issues.append({"id": "preview-timeout", "title": "Проверка списка прервана по времени",
                                   "source": "", "reason": "Не весь список успел провериться за 120 секунд. "
                                   "Проверенные посты сохранены в плане. Для проверки остатка разбейте список на части."})
            except errors.FloodWaitError:
                raise
            except Exception as exc:
                issues.append({"id": "account:" + str(account["id"]), "title": account["label"],
                               "source": "", "reason": error_text(exc)})
            finally:
                if client:
                    await disconnect_after_check(client)
            snapshot["accounts"].append({"account_id": account["id"], "items": items, "issues": issues})
            total += len(items) if settings["mode"] == "watch" else sum(len(i["posts"]) for i in items)
            joins += sum(not i["joined"] for i in items)
            issue_count += len(issues)
            lines.append(account["label"] + ":")
            for item in items:
                lines.append(f"  {item['title']}")
                if settings["mode"] == "watch":
                    lines.append(f"    Обсуждение — {item['discussion_title']}. "
                                 f"{'Уже состоит' if item['joined'] else 'Потребуется вступление'}")
                else:
                    lines.extend(f"    {post['source']} → {post['discussion']['title']} "
                                 f"({'уже состоит' if post['discussion']['joined'] else 'вступить'})"
                                 for post in item["posts"])
            lines.extend(f"  ⚠ {i['title']} — {i['reason']}" for i in issues)
        if settings["mode"] == "watch" and not total:
            await message.reply_text("Нет доступных каналов для наблюдения.\n" + "\n".join(lines)[:3000],
                                     reply_markup=MENU)
            return
        job_id = secrets.token_hex(4)
        self.store.new_job(job_id, snapshot)
        report = "\n".join(lines)
        if len(report) > 2400:
            output = io.BytesIO(report.encode("utf-8"))
            output.name = "plan.txt"
            await message.reply_document(output, caption="Полный список получателей")
            report = "Полный список приложен файлом."
        await message.reply_text(
            f"План {job_id}\n{report}\n\nРежим — {MODES[settings['mode']]}.\n"
            + (f"Каналов для наблюдения: {total}. Проверка каждые {settings['poll_seconds']} сек.\n"
               if settings["mode"] == "watch" else f"Комментариев в плане: {total}.\n") +
            f"Чатов обсуждений со вступлением: до {joins}.\n"
            f"Ошибок проверки: {issue_count} (будут в отчёте, остальные чаты продолжат работу).\n"
            f"Между комментариями: {settings['delay']} сек.\n\n"
            "Аккаунты будут работать параллельно. Пауза применяется отдельно для каждого.\n"
            f"Текст:\n{settings['message'][:700]}\n\n"
            + (f"Вложение: {'фото' if settings['media']['kind'] == 'photo' else 'видео'}\n\n"
               if settings.get("media") else "") +
            "Нажатие «Запустить» выполнит вступления и запустит выбранный режим комментирования.",
            reply_markup=keyboard([[("Запустить сейчас", f"run:{job_id}")],
                                   [("⏰ Запустить позже", f"timer:{job_id}"), ("В меню", "menu")]]))

    async def journal(self, message, job_id=None):
        jobs = self.store.jobs()
        if not jobs:
            raise InputError("Журнал пуст")
        job_id = job_id or jobs[0]["id"]
        self.store.job(job_id)
        file = io.BytesIO(report_csv(self.store, job_id))
        file.name = f"journal-{job_id}.csv"
        await message.reply_document(file, caption="sent — отправлено; failed — не отправлено; pending — проверьте вручную.")

    async def on_error(self, update, context):
        log_panel_error(update, context.error)




class PerUserProcessor(BaseUpdateProcessor):
    """Keep each user's input ordered while other users can work independently."""
    def __init__(self):
        super().__init__(16)
        self.locks = {}

    async def initialize(self):
        pass

    async def shutdown(self):
        self.locks.clear()

    async def do_process_update(self, update, coroutine):
        user = getattr(update, "effective_user", None)
        key = user.id if user else None
        async with self.locks.setdefault(key, asyncio.Lock()):
            await coroutine


class PublicPanel:
    def __init__(self, root, key, default_id, default_hash):
        self.root = Path(root).resolve()
        self.key = key
        self.default_id = default_id
        self.default_hash = default_hash
        self.panels = {}

    async def post_init(self, app):
        await app.bot.set_my_commands([
            ("start", "Меню"), ("id", "Мой Telegram ID"),
            ("cancel", "Отменить ввод"), ("stop", "Остановить рассылку"),
            ("status", "Статус задач"), ("help", "Справка по использованию")])
        # Restore timers even when their users have not messaged the bot after restart.
        for path in (self.root / "users").glob("*/bot.sqlite3"):
            if not path.parent.name.isdigit():
                continue
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                scheduled = db.execute("SELECT 1 FROM jobs WHERE state='scheduled' LIMIT 1").fetchone()
            if scheduled:
                await self.user_panel(int(path.parent.name), app)

    async def user_panel(self, user_id, app):
        if user_id not in self.panels:
            store = Store(self.root / "users" / str(user_id), self.key)
            panel = Panel(store, user_id, self.default_id, self.default_hash)
            self.panels[user_id] = panel
            await panel.post_init(app)
        return self.panels[user_id]

    def route(self, method):
        async def dispatch(update, context):
            if (not update.effective_user or not update.effective_chat
                    or update.effective_chat.type != "private"):
                if update.callback_query:
                    await update.callback_query.answer("Откройте личный чат с ботом")
                return
            panel = await self.user_panel(update.effective_user.id, context.application)
            await getattr(panel, method)(update, context)
        return dispatch

    async def post_stop(self, app):
        await asyncio.gather(*(panel.post_stop(app) for panel in self.panels.values()))

    async def post_shutdown(self, app):
        for panel in self.panels.values():
            panel.store.close()
        self.panels.clear()

    async def on_error(self, update, context):
        log_panel_error(update, context.error)


def build_app():
    load_dotenv(ROOT / ".env")
    token = os.environ.get("BOT_TOKEN", "")
    key = os.environ.get("ENCRYPTION_KEY", "")
    if not token or not key:
        raise InputError("Заполните BOT_TOKEN и ENCRYPTION_KEY в .env или настройках BotHost")
    try:
        default_id = int(os.environ.get("TELEGRAM_API_ID", "0"))
    except ValueError:
        raise InputError("TELEGRAM_API_ID должен быть числом") from None
    default_hash = os.environ.get("TELEGRAM_API_HASH", "")
    data_dir = Path(os.environ.get("DATA_DIR", str(ROOT / "data"))).resolve()
    # Validate the encryption key even before the first visitor creates a workspace.
    from cryptography.fernet import Fernet
    Fernet(key.encode())
    panel = PublicPanel(data_dir, key, default_id, default_hash)
    app = (Application.builder().token(token).concurrent_updates(PerUserProcessor())
           .post_init(panel.post_init).post_stop(panel.post_stop)
           .post_shutdown(panel.post_shutdown).build())
    app.add_handler(CommandHandler("start", panel.route("start")))
    app.add_handler(CommandHandler("id", panel.route("identify")))
    app.add_handler(CommandHandler("cancel", panel.route("cancel")))
    app.add_handler(CommandHandler("stop", panel.route("stop")))
    app.add_handler(CommandHandler("status", panel.route("status")))
    app.add_handler(CommandHandler("help", panel.route("help")))
    app.add_handler(CallbackQueryHandler(panel.route("callback")))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE &
                                   (filters.TEXT | filters.Document.ALL | filters.PHOTO | filters.VIDEO)
                                   & ~filters.COMMAND, panel.route("content")))
    app.add_error_handler(panel.on_error)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(name)s %(message)s")
    try:
        build_app().run_polling(drop_pending_updates=True)
    except Exception as error:
        print("Ошибка запуска:", error_text(error))
        raise SystemExit(1)
