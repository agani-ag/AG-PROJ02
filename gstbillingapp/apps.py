from django.apps import AppConfig


class GstbillingappConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'gstbillingapp'

    def ready(self):
        # Keeps every row pointed at the person holding its number (identity.py).
        from . import identity_hooks  # noqa: F401
        # Connects the hooks that queue SyncUp messages (bills, payments, orders).
        from . import syncup_messages  # noqa: F401
        # Connects the desktop sign-in hook that announces logins to Telegram.
        from . import telegram_alerts  # noqa: F401
        # Runs slow work (mail) once a page has gone back to the browser — no threads here.
        from . import after_reply  # noqa: F401
        # Mails each new invoice to the customer, once its page has gone back to the browser.
        from . import invoice_mail  # noqa: F401
        # Mails the customer a receipt when a payment comes to count on the books.
        from . import payment_mail  # noqa: F401