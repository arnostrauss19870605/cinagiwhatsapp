"""Telling the people in charge that calls need attention. Never raises."""

import datetime as dt
import logging

from django.utils import timezone
from django.utils.html import escape

from apps.core.audit import audit

logger = logging.getLogger(__name__)

REPEAT = dt.timedelta(hours=1)


def tell_supervisors(channel, subject, lines):
    """Audit always; email the workspace's owners and administrators at most once an hour."""
    try:
        audit("voice.alert", workspace=channel.workspace, target=channel, subject=subject, detail=lines)
        now = timezone.now()
        if channel.alerted_at and now - channel.alerted_at < REPEAT:
            return False
        type(channel).objects.filter(pk=channel.pk).update(alerted_at=now)

        from apps.accounts.emails import SHELL, _client
        from apps.workspaces.models import WorkspaceMembership

        client = _client()
        if client is None:
            logger.warning("voice alert (email not configured): %s", subject)
            return False
        body = "".join(f'<p style="margin:0 0 12px">{escape(line)}</p>' for line in lines)
        html = SHELL.format(heading=escape(subject), body=body)
        people = WorkspaceMembership.objects.filter(
            workspace=channel.workspace, is_active=True, role__in=WorkspaceMembership.MANAGE_ROLES
        ).select_related("user")
        for membership in people:
            if membership.user.email:
                client.send_mail(membership.user.email, f"{subject} ({channel.display_name})", html,
                                 save_to_sent=False)
        return True
    except Exception:
        logger.exception("voice alert failed")
        return False
