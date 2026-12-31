from datetime import date, timedelta

from django.core import mail
from django.test import TestCase, override_settings

from .models import Apartment, HeatingInfo, Renter
from .services.email import send_heating_info_email, send_heating_info_emails
from .views.heating_info import get_heating_info_context


def months_ago(count: int) -> date:
    """Erster Tag des Monats, der `count` Monate zurückliegt."""
    first = date.today().replace(day=1)
    for _ in range(count):
        first = (first - timedelta(days=1)).replace(day=1)
    return first


@override_settings(SITE_URL='https://example.com', EMAIL_DEBUG_RECIPIENT='', EMAIL_ALWAYS_BCC='')
class HeatingInfoMoveInTest(TestCase):
    """Monate vor dem Einzug dürfen niemals an den aktuellen Mieter gehen."""

    def setUp(self):
        self.apartment = Apartment.objects.create(
            number='1', name='Test', street='Weg 1', postal_code='20095', city='Hamburg', size_in_m2=50)

    def add_renter(self, move_in, move_out=None, email='neu@example.com'):
        return Renter.objects.create(
            apartment=self.apartment, first_name='Vor', last_name='Nach', email=email,
            move_in_date=move_in, move_out_date=move_out)

    def add_info(self, month, kwh=100):
        return HeatingInfo.objects.create(
            apartment=self.apartment, year=month.year, month=month.month, heating_energy_kwh=kwh)

    def test_only_months_before_move_in_sends_nothing(self):
        self.add_renter(months_ago(1))
        infos = [self.add_info(months_ago(3)), self.add_info(months_ago(2))]
        result = send_heating_info_emails()
        self.assertEqual(mail.outbox, [])
        self.assertEqual(len(result['skipped']), 1)
        for info in infos:
            info.refresh_from_db()
            self.assertFalse(info.sent)

    def test_partial_move_in_month_sends_nothing(self):
        self.add_renter(months_ago(1) + timedelta(days=14))
        self.add_info(months_ago(1))
        send_heating_info_emails()
        self.assertEqual(mail.outbox, [])

    def test_mixed_months_only_marks_own_months(self):
        self.add_renter(months_ago(1))
        before = self.add_info(months_ago(2))
        own = self.add_info(months_ago(1))
        result = send_heating_info_emails()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(result['sent'][0]['heating_info_count'], 1)
        before.refresh_from_db()
        own.refresh_from_db()
        self.assertFalse(before.sent)
        self.assertTrue(own.sent)

    def test_future_renter_gets_nothing(self):
        self.add_renter(date.today() + timedelta(days=60))
        self.add_info(months_ago(1))
        send_heating_info_emails()
        self.assertEqual(mail.outbox, [])

    def test_current_renter_is_chosen_over_future_renter(self):
        self.add_renter(date.today() + timedelta(days=60))
        self.add_renter(months_ago(5), date.today() + timedelta(days=30), 'alt@example.com')
        self.add_info(months_ago(1))
        send_heating_info_emails()
        self.assertEqual([m.to for m in mail.outbox], [['alt@example.com']])

    def test_direct_send_refuses_months_before_move_in(self):
        renter = self.add_renter(months_ago(1))
        info = self.add_info(months_ago(2))
        self.assertFalse(send_heating_info_email(renter, [info]))
        self.assertEqual(mail.outbox, [])

    def test_document_contains_no_months_before_move_in(self):
        for move_in in (months_ago(2), months_ago(3) + timedelta(days=14)):
            with self.subTest(move_in=move_in):
                HeatingInfo.objects.all().delete()
                for i in range(1, 7):
                    self.add_info(months_ago(i))
                renter = self.add_renter(move_in)
                context = get_heating_info_context(None, renter.id)
                self.assertEqual([e['date'].date() for e in context['heating']], [months_ago(1), months_ago(2)])
                self.assertTrue(all(e['year_before'] is None for e in context['heating']))

    def test_document_with_12_to_24_months(self):
        """Vorjahreswerte nur, wenn der Monat vor einem Jahr auch vorhanden ist."""
        renter = self.add_renter(months_ago(30))
        for count in range(1, 25):
            self.add_info(months_ago(count), kwh=count)
            if count < 12:
                continue
            with self.subTest(count=count):
                heating = get_heating_info_context(None, renter.id)['heating']
                self.assertEqual([e['actual'] for e in heating], list(range(1, 13)))
                self.assertEqual(
                    [e['year_before'] for e in heating],
                    [i + 12 if i + 12 <= count else None for i in range(1, 13)])
