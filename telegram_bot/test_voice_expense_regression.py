"""Регрессии локального разбора VND; внешние API и сохранение замоканы."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase

from categories.models import Category
from telegram_bot.handlers.voice_handler import VoiceHandler
from telegram_bot.models import TelegramUser, UserState
from telegram_bot.utils.text_parser import TextCommandParser
from telegram_bot.voice.interpreter import VoiceInterpreter
from telegram_bot.voice.intents import VoiceIntentType
from transactions.models import Transaction


PHRASES = (
    'Запиши 56 тысяч донгов в категорию ништяки',
    'Запиши пятьдесят шесть тысяч донгов в категорию ништяки',
    'Запиши 56000 донгов в категорию ништяки',
    'Запиши 56 000 донгов в категорию ништяки',
    'Запиши 56\u00a0000 донгов в категории «ништяки»',
    'Запиши 56\u202f000 VND в категорию "ништяки".',
    '56000 донгов ништяки',
    '56 000 VND ништяки',
)


class VoiceExpenseRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='voice-vnd-regression')
        self.tg = TelegramUser.objects.create(user=self.user, telegram_id=123456)
        self.category = Category.objects.create(
            user=self.user, name='ништяки', type='expense',
        )
        self.state = UserState.objects.create(telegram_user=self.tg)

    def test_phrase_matrix_parser_and_interpreter(self):
        parser = TextCommandParser(self.user)
        interpreter = VoiceInterpreter(self.user)
        with patch.object(interpreter, '_interpret_with_llm') as llm:
            for text in PHRASES:
                with self.subTest(text=text):
                    parsed = parser.parse(text)
                    self.assertTrue(parsed['success'])
                    self.assertEqual(parsed['amount'], Decimal('56000'))
                    self.assertEqual(parsed['currency'], 'VND')
                    self.assertEqual(parsed['category'], self.category)
                    command = interpreter.interpret(text)
                    self.assertEqual(command.intent, VoiceIntentType.CREATE_TRANSACTION)
                    self.assertEqual(command.amount, Decimal('56000'))
                    self.assertEqual(command.currency, 'VND')
                    self.assertEqual(command.category, self.category)
            llm.assert_not_called()
        self.assertEqual(Transaction.objects.count(), 0)

    async def _voice(self, text, user_data):
        handler = VoiceHandler()
        handler.get_or_create_telegram_user = AsyncMock(return_value=self.tg)
        handler.get_user_state = AsyncMock(return_value=self.state)
        handler.handle_error = AsyncMock()
        handler._text_handler.get_or_create_telegram_user = AsyncMock(return_value=self.tg)
        handler._text_handler.get_user_state = AsyncMock(return_value=self.state)
        handler._text_handler.handle_error = AsyncMock()
        handler._router.route = AsyncMock()
        executor = handler._text_handler._command_executor
        executor.send_transaction_created = AsyncMock()
        context = SimpleNamespace(user_data=user_data, bot=MagicMock())
        context.bot.send_message = AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock()))
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        with (
            patch('telegram_bot.handlers.voice_handler.voice_enabled', return_value=True),
            patch('telegram_bot.handlers.voice_handler.extract_incoming_audio', return_value=object()),
            patch('telegram_bot.handlers.voice_handler.resolve_audio_file', new=AsyncMock(return_value=('unused', []))),
            patch('telegram_bot.handlers.voice_handler.build_user_whisper_prompt', return_value=''),
            patch('telegram_bot.handlers.voice_handler.transcribe', return_value=text),
            patch('telegram_bot.handlers.text_handler.TransactionService.create_transaction', new_callable=AsyncMock) as create,
            patch('telegram_bot.handlers.text_handler.TransactionService.update_transaction_amount', new_callable=AsyncMock) as edit,
        ):
            await handler.handle_voice_message(update, context)
        handler.handle_error.assert_not_called()
        handler._text_handler.handle_error.assert_not_called()
        self.assertNotIn('_voice_text_override', context.user_data)
        return handler, create, edit

    async def test_pending_category_replaces_amount_and_currency_once(self):
        self.state.awaiting_category = True
        self.state.current_amount = Decimal('100')
        self.state.context_data = {'entry_currency': 'RUB'}
        await self.state.asave()
        handler, create, edit = await self._voice(PHRASES[4], {})
        handler._router.route.assert_not_called()
        create.assert_awaited_once_with(
            amount=Decimal('56000'), category=self.category,
            transaction_type='expense', currency='VND',
        )
        edit.assert_not_called()
        await self.state.arefresh_from_db()
        self.assertFalse(self.state.awaiting_category)
        self.assertIsNone(self.state.current_amount)
        self.assertEqual(await Transaction.objects.acount(), 0)

    async def test_amount_edit_does_not_create_or_overwrite_transaction(self):
        handler, create, edit = await self._voice(
            PHRASES[0], {'editing_transaction_amount': 999},
        )
        handler._router.route.assert_not_called()
        create.assert_not_called()
        edit.assert_not_called()
        self.assertEqual(await Transaction.objects.acount(), 0)

    async def test_idle_voice_routes_once_without_text_save(self):
        handler, create, edit = await self._voice(PHRASES[0], {})
        handler._router.route.assert_awaited_once()
        command = handler._router.route.await_args.args[-1]
        self.assertEqual(command.amount, Decimal('56000'))
        self.assertEqual(command.currency, 'VND')
        self.assertEqual(command.category, self.category)
        create.assert_not_called()
        edit.assert_not_called()
