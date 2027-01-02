from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.utils import timezone

import bill.middleware as middleware_module
from bill.middleware import (
    BLOCK_EXPIRY,
    AttackBlocklistMiddleware,
    _blocklist,
    _db_synced,
    _normalize_ip,
    _is_suspicious,
)
from bill.models import (
    AccountPeriod, Apartment, Bill, ConsumptionCalc, ConsumptionCalcArgument, CostCenter,
    CostCenterContribution, DynamicBillRule, Meter, MeterPlace, MeterReading,
)


def _get_response_404(request):
    return HttpResponse(status=404)


def _get_response_200(request):
    return HttpResponse(status=200)


class NormalizeIPTest(TestCase):
    def test_ipv4_maps_to_26(self):
        self.assertEqual(_normalize_ip('1.2.3.100'), '1.2.3.64/26')
        self.assertEqual(_normalize_ip('10.0.0.1'), '10.0.0.0/26')
        self.assertEqual(_normalize_ip('192.168.1.63'), '192.168.1.0/26')

    def test_ipv6_maps_to_48(self):
        self.assertEqual(_normalize_ip('2001:db8:1234:5678::1'), '2001:db8:1234::/48')
        self.assertEqual(_normalize_ip('2001:db8:1234::'), '2001:db8:1234::/48')

    def test_invalid_ip_passthrough(self):
        self.assertEqual(_normalize_ip('not-an-ip'), 'not-an-ip')
        self.assertEqual(_normalize_ip(''), '')


class SuspiciousPathTest(TestCase):
    def test_php_files_are_suspicious(self):
        self.assertTrue(_is_suspicious('/style.php'))
        self.assertTrue(_is_suspicious('/wp-admin/admin-ajax.php'))
        self.assertTrue(_is_suspicious('/WP-ADMIN/STYLE.PHP'))  # case-insensitive

    def test_wordpress_paths_are_suspicious(self):
        self.assertTrue(_is_suspicious('/wp-content/plugins/foo.js'))
        self.assertTrue(_is_suspicious('/wp-includes/functions.js'))
        self.assertTrue(_is_suspicious('/wp-login'))

    def test_other_attack_paths_are_suspicious(self):
        self.assertTrue(_is_suspicious('/.env'))
        self.assertTrue(_is_suspicious('/.git/config'))
        self.assertTrue(_is_suspicious('/phpmyadmin/'))
        self.assertTrue(_is_suspicious('/cgi-bin/test'))
        self.assertTrue(_is_suspicious('/shell'))
        self.assertTrue(_is_suspicious('/xmlrpc.xml'))

    def test_legitimate_paths_are_not_suspicious(self):
        self.assertFalse(_is_suspicious('/robots.txt'))
        self.assertFalse(_is_suspicious('/sitemap.xml'))
        self.assertFalse(_is_suspicious('/favicon.ico'))
        self.assertFalse(_is_suspicious('/admin/'))
        self.assertFalse(_is_suspicious('/bill/'))
        self.assertFalse(_is_suspicious('/'))


class BlocklistMiddlewareTest(TestCase):
    def setUp(self):
        _blocklist.clear()
        _db_synced.clear()
        middleware_module._initialized = True  # DB-Laden überspringen
        self.factory = RequestFactory()

    def _request(self, path, ip='1.2.3.100'):
        req = self.factory.get(path)
        req.META['HTTP_X_REAL_IP'] = ip
        return req

    def _middleware(self, get_response=_get_response_404):
        return AttackBlocklistMiddleware(get_response)

    # --- Blocking ---

    @patch('bill.middleware._db_save')
    def test_suspicious_404_blocks_network(self, mock_db_save):
        mw = self._middleware()
        response = mw(self._request('/wp-admin/style.php'))
        self.assertEqual(response.status_code, 404)  # erste Anfrage durch
        self.assertIn('1.2.3.64/26', _blocklist)
        mock_db_save.assert_called_once()

    @patch('bill.middleware._db_save')
    def test_blocked_ip_gets_403_on_any_path(self, _):
        mw = self._middleware()
        mw(self._request('/wp-admin/style.php'))            # Block auslösen
        response = mw(self._request('/robots.txt'))          # legitimer Pfad, trotzdem geblockt
        self.assertEqual(response.status_code, 403)

    @patch('bill.middleware._db_save')
    def test_legitimate_404_does_not_block(self, mock_db_save):
        mw = self._middleware()
        mw(self._request('/robots.txt'))
        self.assertNotIn('1.2.3.64/26', _blocklist)
        mock_db_save.assert_not_called()

    @patch('bill.middleware._db_save')
    def test_200_on_suspicious_path_does_not_block(self, mock_db_save):
        mw = self._middleware(_get_response_200)
        mw(self._request('/wp-admin/style.php'))
        self.assertNotIn('1.2.3.64/26', _blocklist)
        mock_db_save.assert_not_called()

    # --- IPv6 /48 ---

    @patch('bill.middleware._db_save')
    def test_ipv6_blocks_entire_48_network(self, _):
        mw = self._middleware()
        mw(self._request('/shell.php', ip='2001:db8:1234:5678::1'))
        self.assertIn('2001:db8:1234::/48', _blocklist)

        # Andere Adresse im selben /48 wird ebenfalls geblockt
        response = mw(self._request('/robots.txt', ip='2001:db8:1234:9999::2'))
        self.assertEqual(response.status_code, 403)

    # --- Ablauf nach 24h ---

    @patch('bill.middleware._db_delete')
    @patch('bill.middleware._db_save')
    def test_block_expires_after_24h_silence(self, _, mock_db_delete):
        mw = self._middleware()
        mw(self._request('/wp-admin/style.php'))

        # Timestamp auf 25h in der Vergangenheit setzen
        _blocklist['1.2.3.64/26'] = timezone.now() - BLOCK_EXPIRY - timedelta(hours=1)

        response = mw(self._request('/robots.txt'))
        self.assertEqual(response.status_code, 404)          # wieder durchgelassen
        self.assertNotIn('1.2.3.64/26', _blocklist)
        mock_db_delete.assert_called_once_with('1.2.3.64/26')

    @patch('bill.middleware._db_save')
    def test_activity_resets_expiry_timer(self, _):
        mw = self._middleware()
        mw(self._request('/wp-admin/style.php'))

        # Fast abgelaufen (23h)
        _blocklist['1.2.3.64/26'] = timezone.now() - timedelta(hours=23)

        response = mw(self._request('/something'))
        self.assertEqual(response.status_code, 403)          # noch geblockt

    # --- IP-Erkennung via Nginx-Header ---

    @patch('bill.middleware._db_save')
    def test_x_real_ip_header_is_used(self, _):
        mw = self._middleware()
        req = self.factory.get('/shell.php')
        req.META['HTTP_X_REAL_IP'] = '5.6.7.8'
        mw(req)
        self.assertIn('5.6.7.0/26', _blocklist)

    @patch('bill.middleware._db_save')
    def test_x_forwarded_for_last_entry_used_as_fallback(self, _):
        mw = self._middleware()
        req = self.factory.get('/shell.php')
        req.META['HTTP_X_FORWARDED_FOR'] = '10.0.0.1, 5.6.7.8'  # letzter = echter Client
        mw(req)
        self.assertIn('5.6.7.0/26', _blocklist)


class DynamicBillRuleTest(TestCase):
    """
    Aufbau wie in der Praxis: Strom (Kalenderjahr) → Heizung 5 (Kalenderjahr) → Warmwasser
    und Strom → Heizung 7 (versetzter Zeitraum Juli bis Juni).
    """

    def setUp(self):
        self.apartment = Apartment.objects.create(
            name='Ost', number='1', street='Testweg 5', postal_code='12345', city='Teststadt',
            size_in_m2=Decimal('50'))
        self.year = self._period('Jahr 2026', date(2025, 12, 31), date(2026, 12, 31))
        self.heating5_period = self._period('Heizung 5', date(2025, 12, 31), date(2026, 12, 31))
        self.heating7_period = self._period('Heizung 7', date(2025, 6, 30), date(2026, 6, 30))

        self.power = self._cost_center('Strom')
        self.heating5 = self._cost_center('Heizung 5')
        self.heating7 = self._cost_center('Heizung 7')
        self.water = self._cost_center('Erhitzung Warmwasser')

        self._contribution(self.power, 700)
        self.power5 = self._contribution(self.power, 200, 'Strom Heizung 5')
        self.power7 = self._contribution(self.power, None, 'Strom Heizung 7')
        self._contribution(self.heating5, 750)
        self.hot_water = self._contribution(self.heating5, 250, 'Warmwasser')
        self._contribution(self.heating7, 1)
        self._contribution(self.water, 1)

        self._bill(self.power, self.year, '500.00')
        self._bill(self.heating5, self.heating5_period, '900.00')
        self._bill(self.heating7, self.heating7_period, '300.00')
        self._bill(self.water, self.year, '10.00')

        self.rule5 = self._rule('Strom Heizung 5', self.power5, self.heating5)
        self.rule7 = self._rule('Strom Heizung 7', self.power7, self.heating7)
        self.rule_water = self._rule('Warmwasser Öl', self.hot_water, self.water)

    def _period(self, text, start, end, year=2026):
        return AccountPeriod.objects.create(text=text, start_date=start, end_date=end, billing_year=year)

    def _cost_center(self, text):
        return CostCenter.objects.create(text=text, is_oiltank=False)

    def _contribution(self, cost_center, consumption, designation=''):
        """Fester Verbrauch, oder bei None ein Zähler mit 60 kWh in 2025/II, 40 in 2026/I, 60 in 2026/II"""
        calc = ConsumptionCalc.objects.create(
            name=designation or 'Wohnung', operator='+', start_date=date(2020, 1, 1))
        if consumption is None:
            place = MeterPlace.objects.create(name=designation, type='EL')
            meter = Meter.objects.create(
                place=place, meter_number='1', build_in_date=date(2020, 1, 1),
                calibrated_until_date=date(2030, 1, 1))
            for day, reading in ((date(2025, 6, 30), 0), (date(2025, 12, 31), 60),
                                 (date(2026, 6, 30), 100), (date(2026, 12, 31), 160)):
                MeterReading.objects.create(meter=meter, date=day, meter_reading=reading)
            ConsumptionCalcArgument.objects.create(consumption_calc=calc, position=1, meter_place=place)
        else:
            ConsumptionCalcArgument.objects.create(
                consumption_calc=calc, position=1, value=consumption, unit='kWh', explanation='Test')
        return CostCenterContribution.objects.create(
            cost_center=cost_center, apartment=None if designation else self.apartment,
            special_designation=designation, consumption_calc=calc)

    def _bill(self, cost_center, period, value):
        return Bill.objects.create(
            text='Rechnung', bill_date=period.end_date, bill_number='1', value=Decimal(value),
            from_date=period.start_date, to_date=period.end_date, cost_center=cost_center, account_period=period)

    def _rule(self, text, source, target, **kwargs):
        rule = DynamicBillRule(
            text=text, source_contribution=source, target_cost_center=target,
            **{'first_billing_year': 2026, **kwargs})
        rule.full_clean()
        rule.save()
        return rule

    def _dynamic(self, period, cost_center):
        return [b for b in period.get_all_bills(cost_center=cost_center) if b.dynamic_key]

    def test_same_period_takes_full_share(self):
        # Strom gesamt: 700 + 200 + 100 kWh = 1000 kWh für 500 €
        bill, = self._dynamic(self.heating5_period, self.heating5)
        self.assertEqual(bill.value, Decimal('100.00'))
        self.assertIsNone(bill.pk)

    def test_shifted_period_uses_consumption_of_target_period(self):
        # Juli 2025 bis Juni 2026: 100 kWh zu 0,50 €
        MeterReading.objects.filter(date=date(2025, 6, 30)).update(meter_reading=-20)
        bill, = self._dynamic(self.heating7_period, self.heating7)
        self.assertEqual(bill.value, Decimal('60.00'))
        self.assertEqual((bill.from_date, bill.to_date), (date(2025, 6, 30), date(2026, 6, 30)))

    def test_chained_rules(self):
        # Heizung 5: 900 € + 100 € Strom, davon 25 %
        bill, = self._dynamic(self.year, self.water)
        self.assertEqual(bill.value, Decimal('250.00'))

    def test_changes_in_source_are_reflected_and_nothing_is_stored(self):
        self._bill(self.power, self.year, '500.00')
        bill, = self._dynamic(self.year, self.water)
        self.assertEqual(bill.value, Decimal('275.00'))
        self.assertEqual(Bill.objects.count(), 5)

    def test_split_source_periods_give_one_bill_each(self):
        self.heating5_period.end_date = date(2026, 4, 30)
        self.heating5_period.save()
        second = self._period('Heizung 5 II', date(2026, 4, 30), date(2026, 12, 31))
        self._bill(self.heating5, second, '400.00')
        DynamicBillRule.objects.filter(pk=self.rule5.pk).delete()
        self.assertEqual([b.value for b in self._dynamic(self.year, self.water)],
                         [Decimal('225.00'), Decimal('100.00')])

    def test_rule_only_applies_to_its_years(self):
        DynamicBillRule.objects.update(first_billing_year=2027)
        self.assertEqual(self._dynamic(self.year, self.water), [])
        DynamicBillRule.objects.update(first_billing_year=2020, last_billing_year=2025)
        self.assertEqual(self._dynamic(self.year, self.water), [])

    def test_missing_source_bills_raise_error(self):
        Bill.objects.filter(cost_center=self.power).delete()
        with self.assertRaisesMessage(ValueError, "Keine Rechnungen für die Quell-Kostenstelle 'Strom'"):
            self.heating5_period.get_all_bills()

    def test_cycle_is_rejected(self):
        back = self._contribution(self.water, 1, 'Zurück')
        with self.assertRaisesMessage(ValidationError, 'Zirkelbezug'):
            self._rule('Zirkel', back, self.power)
        DynamicBillRule.objects.create(
            text='Zirkel', source_contribution=back, target_cost_center=self.power, first_billing_year=2026)
        with self.assertRaisesMessage(ValueError, 'Zirkelbezug'):
            self.year.get_all_bills()

    def test_views_show_dynamic_bills(self):
        self.client.force_login(get_user_model().objects.create_superuser('test', password='test'))
        for url in ('/bill/yearly-calculation/2026/', '/bill/tax-overview/2026/'):
            response = self.client.get(url)
            self.assertContains(response, 'Warmwasser Öl')
            self.assertContains(response, 'Strom Heizung 7')
        self.assertEqual(self.client.get('/admin/bill/dynamicbillrule/add/').status_code, 200)
        self.assertEqual(self.client.get('/admin/bill/dynamicbillrule/').status_code, 200)

    def test_tax_overview_counts_each_dynamic_bill(self):
        self.client.force_login(get_user_model().objects.create_superuser('test', password='test'))
        response = self.client.get('/bill/tax-overview/2026/')
        # Alle Kosten landen genau einmal bei der Wohnung: 500 + 900 + 300 + 10 €, zzgl. 50 € Strom Heizung 7
        # aus dem versetzten Zeitraum, abzgl. 50 € Sonderposten Strom Heizung 7 im Kalenderjahr
        self.assertAlmostEqual(response.context['grand_total'], Decimal('1710.00'), places=2)
