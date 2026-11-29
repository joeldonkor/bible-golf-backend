import logging
import threading

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .emails import send_welcome_email
from .models import User

logger = logging.getLogger(__name__)


def _send_welcome_async(user: User) -> None:
    # Works from the in-memory instance: the email needs only the address and
    # name, and a query here would open a DB connection this thread never closes.
    try:
        send_welcome_email(user)
    except Exception:
        logger.exception("Failed to send welcome email to user %s", user.pk)


@receiver(post_save, sender=User)
def on_user_created(sender, instance, created, **kwargs):
    if not created:
        return
    # After commit, so a rolled-back registration never gets a welcome email.
    transaction.on_commit(
        lambda: threading.Thread(
            target=_send_welcome_async, args=(instance,), daemon=True
        ).start()
    )
