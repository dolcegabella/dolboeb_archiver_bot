import asyncio
import logging
import os
import tempfile
import zipfile
from typing import Dict, List
import sys
from datetime import datetime

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest
from telegram.error import TimedOut, NetworkError

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8743878948:AAEiM_UcmKDvWDtPMzmTa8ArTzHsFvl9iow")


class UserSession:
    __slots__ = ['collecting', 'files', 'waiting_for_zip_name', 'tmp_dir']
    
    def __init__(self, user_id: int) -> None:
        self.collecting: bool = False
        self.files: List[str] = []
        self.waiting_for_zip_name: bool = False
        self.tmp_dir = os.path.join(tempfile.gettempdir(), f"tg_zip_{user_id}")
        os.makedirs(self.tmp_dir, exist_ok=True)


user_sessions: Dict[int, UserSession] = {}

def get_user_session(user_id: int) -> UserSession:
    if user_id not in user_sessions:
        user_sessions[user_id] = UserSession(user_id)
    return user_sessions[user_id]


_MAIN_KEYBOARD = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("Начать сбор документов", callback_data="start_collect"),
        InlineKeyboardButton("Закончить и заархивировать", callback_data="stop_collect"),
    ],
    [
        InlineKeyboardButton("❌ Отменить сбор", callback_data="cancel_collect"),
    ]
])


def cleanup_user_files(user_id: int, session: UserSession) -> None:
    """Очищает все файлы пользователя"""
    for fpath in session.files:
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except OSError:
            pass
    
    session.files.clear()
    session.collecting = False
    session.waiting_for_zip_name = False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Привет! Я собираю документы в zip архив.\n"
            "1) Нажми «Начать сбор документов»\n"
            "2) Пришли мне все нужные файлы\n"
            "3) Нажми «Закончить и заархивировать» и введи название архива.",
            reply_markup=_MAIN_KEYBOARD,
        )


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    session = get_user_session(user_id)

    if query.data == "start_collect":
        cleanup_user_files(user_id, session)
        session.collecting = True
        await query.edit_message_text(
            "Сбор документов начат.\n"
            "Отправляй мне документы (как файлы или документы).\n"
            "Когда закончишь — нажми «Закончить и заархивировать».",
            reply_markup=_MAIN_KEYBOARD,
        )
    elif query.data == "stop_collect":
        if not session.collecting or not session.files:
            await query.edit_message_text(
                "Пока нет собранных документов.\n"
                "Сначала нажми «Начать сбор документов» и пришли файлы.",
                reply_markup=_MAIN_KEYBOARD,
            )
            return
        session.collecting = False
        session.waiting_for_zip_name = True
        await query.edit_message_text("Введи, пожалуйста, название для zip архива (без расширения).")
    elif query.data == "cancel_collect":
        cleanup_user_files(user_id, session)
        await query.edit_message_text(
            "✅ Сбор отменён. Все файлы удалены.\n"
            "Можешь начать новый сбор документов.",
            reply_markup=_MAIN_KEYBOARD,
        )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.message.document is None:
        return

    user_id = update.message.from_user.id
    session = get_user_session(user_id)

    if not session.collecting:
        await update.message.reply_text(
            "Сейчас сбор не активен.\n"
            "Нажми кнопку «Начать сбор документов», чтобы начать.",
            reply_markup=_MAIN_KEYBOARD,
        )
        return

    document = update.message.document
    
    # Максимальное количество попыток загрузки
    max_retries = 3
    for attempt in range(max_retries):
        try:
            file = await document.get_file(read_timeout=120, connect_timeout=60)
            local_path = os.path.join(session.tmp_dir, document.file_name or f"file_{document.file_id}")
            
            await file.download_to_drive(custom_path=local_path)
            session.files.append(local_path)
            
            await update.message.reply_text(
                f"Файл «{document.file_name}» добавлен в список для архива.\n"
                f"Всего файлов: {len(session.files)}\n"
                "Когда закончишь — нажми «Закончить и заархивировать».",
                reply_markup=_MAIN_KEYBOARD,
            )
            return  # Успешно загрузили, выходим из цикла
            
        except (TimedOut, NetworkError) as e:
            if attempt == max_retries - 1:  # Последняя попытка
                logger.error(f"Ошибка при загрузке файла после {max_retries} попыток: {e}")
                await update.message.reply_text(
                    "Не удалось загрузить файл после нескольких попыток. Попробуйте позже.",
                    reply_markup=_MAIN_KEYBOARD,
                )
                return
            else:
                # Экспоненциальная задержка перед повторной попыткой
                wait_time = 2 ** attempt
                logger.warning(f"Таймаут при загрузке, повторная попытка через {wait_time}с")
                await asyncio.sleep(wait_time)
                
        except Exception as e:
            logger.error(f"Неожиданная ошибка при загрузке файла: {e}")
            await update.message.reply_text(
                "Произошла ошибка при загрузке файла. Попробуйте еще раз.",
                reply_markup=_MAIN_KEYBOARD,
            )
            return


def create_zip_archive(zip_path: str, files: List[str]) -> None:
    """Создает zip архив из списка файлов"""
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fpath in files:
                try:
                    if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                        zf.write(fpath, os.path.basename(fpath))
                except (OSError, IOError) as e:
                    logger.warning(f"Не удалось добавить файл {fpath}: {e}")
                    continue
    except Exception as e:
        logger.error(f"Ошибка при создании архива: {e}")
        raise


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.message.text is None:
        return

    user_id = update.message.from_user.id
    session = get_user_session(user_id)

    if session.waiting_for_zip_name:
        zip_name_raw = update.message.text.strip()
        if not zip_name_raw:
            await update.message.reply_text(
                "Название не может быть пустым. Введи другое название.",
                reply_markup=_MAIN_KEYBOARD,
            )
            return

        zip_name = f"{zip_name_raw}.zip"
        zip_path = os.path.join(session.tmp_dir, zip_name)

        status_msg = await update.message.reply_text("⏳ Создаю архив...")

        try:
            files_to_zip = session.files.copy()
            
            # Создаем архив в потоке
            await asyncio.to_thread(create_zip_archive, zip_path, files_to_zip)

            await status_msg.edit_text("📤 Отправляю архив...")

            # Проверяем размер файла перед отправкой
            file_size = os.path.getsize(zip_path)
            if file_size > 50 * 1024 * 1024:  # 50 MB
                await status_msg.edit_text(
                    f"Архив получился слишком большим ({file_size // 1024 // 1024} MB). "
                    "Telegram ограничивает размер файлов до 50 MB."
                )
                cleanup_user_files(user_id, session)
                return

            # Отправляем файл с увеличенными таймаутами и повторными попытками
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    with open(zip_path, "rb") as f:
                        await update.message.reply_document(
                            document=f,
                            filename=zip_name,
                            caption="Готово! Вот твой zip архив.",
                            read_timeout=180,
                            write_timeout=180,
                        )
                    break  # Успешно отправили
                    
                except (TimedOut, NetworkError) as e:
                    if attempt == max_retries - 1:
                        raise
                    wait_time = 2 ** attempt
                    logger.warning(f"Таймаут при отправке, повтор через {wait_time}с")
                    await asyncio.sleep(wait_time)
            
            await status_msg.delete()
            
            # Очищаем сессию
            cleanup_user_files(user_id, session)
            
            await update.message.reply_text(
                "Архив создан и отправлен! Можешь начать новый сбор документов.",
                reply_markup=_MAIN_KEYBOARD,
            )
            
        except Exception as e:
            logger.exception("Ошибка при создании ZIP")
            await update.message.reply_text(
                f"Произошла ошибка при создании архива: {str(e)[:100]}",
                reply_markup=_MAIN_KEYBOARD,
            )
            cleanup_user_files(user_id, session)
            
        return

    await update.message.reply_text(
        "Я собираю документы в zip архив.\n"
        "Нажми «Начать сбор документов», отправь файлы, затем «Закончить и заархивировать».",
        reply_markup=_MAIN_KEYBOARD,
    )


async def run_bot() -> None:
    """Асинхронная функция запуска бота"""
    if not BOT_TOKEN:
        raise RuntimeError("Не задан токен бота. Укажи его в переменной TELEGRAM_BOT_TOKEN")

    # КРИТИЧЕСКИ ВАЖНО: Увеличиваем pool_timeout до 60 секунд [citation:3][citation:9]
    # Это предотвращает ошибки "pool timeout", когда все соединения заняты
    request = HTTPXRequest(
        connection_pool_size=20,  # Увеличиваем размер пула соединений
        connect_timeout=60.0,      # Таймаут подключения
        read_timeout=60.0,         # Таймаут чтения
        write_timeout=60.0,        # Таймаут записи
        pool_timeout=60.0,          # Таймаут ожидания свободного соединения в пуле [citation:3]
    )

    # Создаем приложение с кастомным request
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .request(request)
        .build()
    )

    # Добавляем обработчики
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(handle_buttons))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Бот запущен. Нажми Ctrl+C для остановки.")
    
    # Запускаем бота с обработкой ошибок подключения
    retry_count = 0
    max_retries = 10  # Увеличиваем количество попыток
    
    while retry_count < max_retries:
        try:
            await application.initialize()
            await application.start()
            
            # Важно: Используем polling с правильными параметрами
            await application.updater.start_polling(
                allowed_updates=["message", "callback_query"],
                drop_pending_updates=True,
                poll_interval=0.5,    # Интервал опроса
                timeout=30,            # Таймаут long polling [citation:5]
                error_callback=handle_polling_error,  # Обработчик ошибок polling
            )
            
            # Держим бота запущенным
            while True:
                await asyncio.sleep(1)
                
        except (ConnectionError, TimeoutError, TimedOut, NetworkError) as e:
            retry_count += 1
            logger.error(f"Ошибка подключения (попытка {retry_count}/{max_retries}): {e}")
            
            if retry_count < max_retries:
                # Экспоненциальная задержка перед повторной попыткой
                wait_time = min(2 ** retry_count, 60)
                logger.info(f"Повторная попытка через {wait_time} секунд...")
                await asyncio.sleep(wait_time)
                
                # Останавливаем текущую сессию
                try:
                    await application.updater.stop()
                    await application.stop()
                    await application.shutdown()
                except:
                    pass
                    
                # Создаем новый request и application
                request = HTTPXRequest(
                    connection_pool_size=20,
                    connect_timeout=60.0,
                    read_timeout=60.0,
                    write_timeout=60.0,
                    pool_timeout=60.0,
                )
                
                application = (
                    ApplicationBuilder()
                    .token(BOT_TOKEN)
                    .request(request)
                    .build()
                )
                
                # Переназначаем обработчики
                application.add_handler(CommandHandler("start", start))
                application.add_handler(CallbackQueryHandler(handle_buttons))
                application.add_handler(MessageHandler(filters.Document.ALL, handle_document))
                application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
            else:
                logger.error("Превышено максимальное количество попыток подключения")
                raise
                
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception(f"Неожиданная ошибка: {e}")
            break
        finally:
            # Останавливаем бота
            try:
                await application.updater.stop()
                await application.stop()
                await application.shutdown()
            except:
                pass


def handle_polling_error(error: Exception) -> None:
    """Обработчик ошибок polling"""
    logger.error(f"Ошибка в polling: {error}")


def main():
    """Главная функция для запуска бота"""
    # Для Windows используем правильную политику
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    
    # Создаем event loop
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
        # Запускаем бота
        loop.run_until_complete(run_bot())
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем.")
    except Exception as e:
        logger.exception(f"Критическая ошибка: {e}")
    finally:
        # Закрываем loop
        try:
            # Отменяем все задачи
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            
            loop.close()
        except:
            pass


if __name__ == "__main__":
    main()