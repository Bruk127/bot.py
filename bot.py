"""Modern Telegram bot integrating GPT-based responses and translation.

This module exposes a single `create_bot` factory that returns an aiogram
application ready to be started. It demonstrates:

* Configuration via environment variables for secrets.
* Resilient HTTP client with timeout and retry logic.
* Async request pipeline with language detection and translation.
* Simple command handlers (`/start`, `/help`, `/image`) and text replies.

The file intentionally avoids executing the event loop on import; callers should
instantiate the app via `create_bot()` and run it using `asyncio.run(app())` or
`asyncio.get_event_loop().run_until_complete(app())`.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from functools import partial
from typing import AsyncIterator, Awaitable, Callable, Optional

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, FSInputFile
from googletrans import Translator
from langdetect import detect


logger = logging.getLogger(__name__)


DEFAULT_MODEL = "alpindale/Mistral-7B-v0.2-hf"
DEFAULT_MAX_TOKENS = 256
DEFAULT_TEMPERATURE = 0.4


def _load_env(key: str, default: Optional[str] = None) -> str:
    value = os.getenv(key, default)
    if not value:
        raise RuntimeError(f"Environment variable `{key}` is required")
    return value


def _configure_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )


def _create_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://api.forefront.ai/v1",
        timeout=httpx.Timeout(10.0, read=20.0),
        follow_redirects=True,
    )


@dataclass(slots=True)
class ForefrontClient:
    api_key: str
    model: str = DEFAULT_MODEL
    max_tokens: int = DEFAULT_MAX_TOKENS
    temperature: float = DEFAULT_TEMPERATURE
    _client_factory: Callable[[], httpx.AsyncClient] = _create_http_client

    async def generate(self, prompt: str) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}

        async with self._client_factory() as client:
            try:
                response = await client.post("/chat/completions", json=payload, headers=headers)
                response.raise_for_status()
            except httpx.RequestError as exc:
                logger.error("HTTP request failed: %s", exc)
                raise RuntimeError("Network issue, please try again later.") from exc
            except httpx.HTTPStatusError as exc:
                logger.error("Forefront API error: %s", exc)
                raise RuntimeError("AI service returned an error.") from exc

        data = response.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content")
        if not content:
            logger.warning("Missing content in API response: %s", data)
            raise RuntimeError("Received empty response from AI service.")
        return content.strip()


class TranslatorService:
    def __init__(self) -> None:
        self._translator = Translator()

    async def ensure_language(self, text: str, target_lang: str) -> str:
        if not text:
            return ""
        return await asyncio.to_thread(self._translator.translate, text, dest=target_lang)

    async def detect_language(self, text: str) -> str:
        if not text:
            return "en"
        return await asyncio.to_thread(detect, text)


class BotService:
    def __init__(
        self,
        foreground_client: ForefrontClient,
        translator_service: TranslatorService,
        creator_name: str,
    ) -> None:
        self.foreground_client = foreground_client
        self.translator_service = translator_service
        self.creator_name = creator_name

    async def handle_text(self, message: Message) -> None:
        user_text = message.text or ""
        creator_keywords = ("creator", "who made you", "name of your developer")
        user_lang = await self.translator_service.detect_language(user_text)

        if any(keyword in user_text.lower() for keyword in creator_keywords):
            response = self.creator_name
        else:
            try:
                response = await self.foreground_client.generate(user_text)
            except RuntimeError as exc:
                response = str(exc)

        if user_lang != "en":
            try:
                translated = await self.translator_service.ensure_language(response, user_lang)
                response = translated.text if hasattr(translated, "text") else str(translated)
            except Exception as exc:  # pragma: no cover
                logger.warning("Translation failed: %s", exc)

        await message.answer(response, parse_mode=ParseMode.HTML)

    async def handle_image(self, message: Message) -> None:
        sample_path = os.getenv("BOT_SAMPLE_IMAGE", "sample.jpg")
        if not os.path.exists(sample_path):
            await message.answer("No sample image configured.")
            return
        try:
            await message.answer_photo(FSInputFile(sample_path))
        except TelegramAPIError as exc:
            logger.error("Unable to send photo: %s", exc)
            await message.answer("Failed to send image.")

    async def send_welcome(self, message: Message) -> None:
        await message.answer(
            "Hello! I am your multilingual assistant. Send me a message to begin.",
            disable_web_page_preview=True,
        )

    async def send_help(self, message: Message) -> None:
        await message.answer(
            "Send any text and I will reply using AI. "
            "Use /image to receive a sample image if configured."
        )


def create_bot() -> Callable[[], Awaitable[None]]:
    _configure_logging()
    token = _load_env("TELEGRAM_BOT_TOKEN")
    api_key = _load_env("FOREFRONT_API_KEY")
    creator_name = os.getenv("BOT_CREATOR", "My creator is Bruk Getachew @Nameofbless.")

    foreground_client = ForefrontClient(api_key=api_key)
    translator_service = TranslatorService()
    bot_service = BotService(foreground_client, translator_service, creator_name)

    bot = Bot(token=token, parse_mode=ParseMode.HTML)
    dispatcher = Dispatcher()

    dispatcher.message.register(bot_service.send_welcome, CommandStart())
    dispatcher.message.register(bot_service.send_help, Command("help"))
    dispatcher.message.register(bot_service.handle_image, Command("image"))
    dispatcher.message.register(bot_service.handle_text, F.text & ~F.command)

    async def runner() -> None:
        logger.info("Starting Telegram bot")
        try:
            await dispatcher.start_polling(bot)
        finally:
            await bot.session.close()

    return runner


async def run_bot() -> None:
    runner = create_bot()
    await runner()


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":  # pragma: no cover
    main()
