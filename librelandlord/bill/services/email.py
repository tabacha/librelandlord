"""
Email service for LibreLandlord.

Provides functions for sending emails with support for a debug mode
that redirects all emails to a test address.
"""

from django.core.mail import EmailMessage
from django.conf import settings
from django.template.loader import render_to_string
from datetime import date

from ..models import Renter, HeatingInfo, Landlord

import logging

logger = logging.getLogger(__name__)


def get_recipient_email(email: str) -> str:
    """
    Returns the actual recipient address.

    If EMAIL_DEBUG_RECIPIENT is set, returns that address instead of the original.
    """
    debug_recipient = getattr(settings, 'EMAIL_DEBUG_RECIPIENT', '')
    if debug_recipient:
        logger.info(f"Debug mode: Email to {email} redirected to {debug_recipient}")
        return debug_recipient
    return email


def is_month_after_move_in(renter: Renter, heating_info: HeatingInfo) -> bool:
    """
    Returns True only if the renter had already moved in on the first day of the month.

    A partial move-in month is excluded, because its values include consumption
    from before the move-in. The PDF/JSON (get_heating_info_context) uses the same rule.
    """
    return date(heating_info.year, heating_info.month, 1) >= renter.move_in_date


def send_heating_info_email(renter: Renter, heating_infos: list) -> bool:
    """
    Sends an email with the heating info link to a renter.

    Args:
        renter: The renter to send the email to.
        heating_infos: List of HeatingInfo entries to mark as sent on success.

    Returns:
        True on success, False on error.
    """
    if not renter.email:
        logger.warning(f"No email address for renter {renter}.")
        return False

    if not renter.wants_heating_info:
        logger.info(f"Renter {renter} has unsubscribed from heating info.")
        return False

    # Safety net: never notify a renter about months before their move-in
    if not heating_infos or not all(is_month_after_move_in(renter, hi) for hi in heating_infos):
        logger.error(f"Refusing to send heating info to {renter}: no months or months before move-in.")
        return False

    site_url = getattr(settings, 'SITE_URL', '')
    if not site_url:
        logger.error("SITE_URL not configured.")
        return False

    pdf_url = f"{site_url}/bill/heating_info/token/{renter.token}.pdf"
    json_url = f"{site_url}/bill/heating_info/token/{renter.token}.json"
    unsubscribe_url = f"{site_url}/bill/heating_info/token/{renter.token}/unsubscribe"

    recipient = get_recipient_email(renter.email)
    debug_mode = getattr(settings, 'EMAIL_DEBUG_RECIPIENT', '')

    subject = "Ihre monatliche Heizungsinformation"

    # Show original recipient in debug mode
    debug_info = ""
    if debug_mode:
        debug_info = f"\n\n[DEBUG: Original recipient would be: {renter.email}]"

    landlord = Landlord.get_instance()

    message = render_to_string('heating_info_email.txt', {
        'first_name': renter.first_name,
        'last_name': renter.last_name,
        'pdf_url': pdf_url,
        'json_url': json_url,
        'unsubscribe_url': unsubscribe_url,
        'landlord_name': landlord.name if landlord else "Ihr Vermieter",
        'landlord_street': landlord.street if landlord else "",
        'landlord_postal_code': landlord.postal_code if landlord else "",
        'landlord_city': landlord.city if landlord else "",
        'landlord_phone': landlord.phone if landlord else "",
        'landlord_email': landlord.email if landlord else "",
        'debug_info': debug_info,
    })

    # Build BCC list
    bcc = []
    always_bcc = getattr(settings, 'EMAIL_ALWAYS_BCC', '')
    if always_bcc:
        bcc.append(always_bcc)

    # Build email with custom headers
    email = EmailMessage(
        subject=subject,
        body=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient],
        bcc=bcc,
        headers={
            # Custom header for filtering
            'X-LibreLandlord': 'heating-info',
            'X-LibreLandlord-Apartment': renter.apartment.name,
            # List-Unsubscribe headers (RFC 2369 / RFC 8058)
            'List-Unsubscribe': f'<{unsubscribe_url}>',
            'List-Unsubscribe-Post': 'List-Unsubscribe=One-Click',
            # Prevent auto-replies (vacation messages, etc.)
            'X-Auto-Response-Suppress': 'All',
            'Auto-Submitted': 'auto-generated',
            # Indicate bulk/automated mail
            'Precedence': 'bulk',
        }
    )

    try:
        email.send(fail_silently=False)
        logger.info(f"Heating info email sent to {recipient} (renter: {renter}).")

        # On success: mark all HeatingInfo entries as sent
        for hi in heating_infos:
            hi.sent = True
            hi.save(update_fields=['sent'])

        return True
    except Exception as e:
        logger.error(f"Error sending email to {recipient}: {e}")
        # On error: do NOT modify the sent field
        return False


def send_heating_info_emails() -> dict:
    """
    Sends heating info emails to all renters with new (unsent) HeatingInfo entries.

    Finds all HeatingInfo entries with sent=False, groups them by apartment/renter,
    and sends only one email per renter. On success, all affected HeatingInfo
    entries are marked as sent=True.

    Months before the renter's move-in never trigger an email and stay unsent.

    Returns:
        dict with 'sent', 'skipped', 'errors' lists
    """
    today = date.today()
    result = {
        'sent': [],
        'skipped': [],
        'errors': []
    }

    # Find all unsent HeatingInfo entries, grouped by apartment
    unsent_heating_infos = HeatingInfo.objects.filter(
        sent=False
    ).select_related('apartment').order_by('apartment_id', '-year', '-month')

    # Group by apartment
    apartments_with_unsent = {}
    for hi in unsent_heating_infos:
        apt_id = hi.apartment_id
        if apt_id not in apartments_with_unsent:
            apartments_with_unsent[apt_id] = {
                'apartment': hi.apartment,
                'heating_infos': []
            }
        apartments_with_unsent[apt_id]['heating_infos'].append(hi)

    if not apartments_with_unsent:
        logger.info("No unsent HeatingInfo entries found.")
        return result

    # For each apartment, find the active renter and send email
    for apt_id, data in apartments_with_unsent.items():
        apartment = data['apartment']
        heating_infos = data['heating_infos']

        # Find active renter for this apartment
        active_renters = Renter.objects.filter(
            apartment=apartment,
            email__isnull=False,
            wants_heating_info=True
        ).exclude(
            email=''
        ).order_by('move_in_date', 'id')

        # Only renters who haven't moved out yet
        active_renters = [
            r for r in active_renters
            if r.move_out_date is None or r.move_out_date >= today
        ]

        if not active_renters:
            result['skipped'].append({
                'apartment': str(apartment),
                'reason': 'No active renter with email found'
            })
            continue

        # Take the first active renter (usually there's only one) who already
        # lived in the apartment during at least one of the unsent months
        for renter in active_renters:
            renter_heating_infos = [hi for hi in heating_infos if is_month_after_move_in(renter, hi)]
            if renter_heating_infos:
                break
        else:
            result['skipped'].append({
                'apartment': str(apartment),
                'reason': 'Only months before move-in of the active renter'
            })
            continue

        success = send_heating_info_email(renter, renter_heating_infos)
        if success:
            result['sent'].append({
                'renter': str(renter),
                'apartment': str(apartment),
                'heating_info_count': len(renter_heating_infos)
            })
        else:
            result['errors'].append({
                'renter': str(renter),
                'apartment': str(apartment),
                'reason': 'Email sending failed'
            })

    logger.info(
        f"Heating info emails sent: {len(result['sent'])} sent, "
        f"{len(result['skipped'])} skipped, {len(result['errors'])} errors"
    )

    return result
