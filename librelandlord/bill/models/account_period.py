from django.db import models
from django.utils.translation import gettext_lazy as _
from django.db.models import Q
from django.core.validators import MinValueValidator, MaxValueValidator
from datetime import date
from typing import List, NamedTuple, Dict, Optional
from decimal import Decimal
import logging

logger = logging.getLogger(__name__)


def __str__(self):
    return f"{self.date} {self.text} {self.value}"


class AccountPeriod(models.Model):
    text = models.CharField(
        max_length=27, verbose_name=_("Account Period Name"))
    start_date = models.DateField(verbose_name=_("Start Date"))
    end_date = models.DateField(verbose_name=_("End Date"))
    billing_year = models.PositiveIntegerField(
        verbose_name=_("Billing Year"),
        validators=[MinValueValidator(2000), MaxValueValidator(2100)],
        help_text=_("The billing year for this account period (e.g., 2025)")
    )

    def __str__(self):
        return f"{self.text} {self.start_date} {self.end_date}"

    class CostCenterSummary(NamedTuple):
        """Zusammenfassung der Rechnungen pro CostCenter"""
        cost_center: 'CostCenter'
        bills: List['Bill']
        total_amount: Decimal
        bill_count: int
        date_range: Dict[str, date]  # {'earliest': date, 'latest': date}
        # Verbrauchsberechnung
        cost_center_calculation: Optional['CostCenter.CostCenterCalculation']

    class AccountPeriodCalculation(NamedTuple):
        """Vollständige Berechnung für eine AccountPeriod"""
        account_period: 'AccountPeriod'
        cost_center_summaries: List['CostCenterSummary']
        grand_total: Decimal
        total_bill_count: int
        cost_center_count: int

    def get_all_bills(self, cost_center: 'CostCenter' = None, _active_rules=()) -> List['Bill']:
        """
        Liefert alle Rechnungen dieser AccountPeriod: gespeicherte und dynamisch berechnete.

        Eine DynamicBillRule greift nur, wenn ihre Ziel-Kostenstelle in dieser AccountPeriod
        mindestens eine gespeicherte Rechnung hat.

        Args:
            cost_center: Optional - nur Rechnungen dieses CostCenters
            _active_rules: Intern - IDs der gerade berechneten Regeln (Schutz vor Zirkelbezügen)

        Returns:
            Liste von Bills, sortiert nach CostCenter-Text und Rechnungsdatum

        Raises:
            ValueError: Wenn eine dynamische Rechnung nicht berechnet werden kann
        """
        from .bill import Bill
        from .dynamic_bill_rule import DynamicBillRule

        stored_bills = Bill.objects.filter(account_period=self).select_related('cost_center', 'account_period')
        if cost_center is not None:
            stored_bills = stored_bills.filter(cost_center=cost_center)
        bills = list(stored_bills)

        rules = DynamicBillRule.objects.filter(
            Q(last_billing_year__isnull=True) | Q(last_billing_year__gte=self.billing_year),
            first_billing_year__lte=self.billing_year,
            target_cost_center__in={bill.cost_center_id for bill in bills},
        ).select_related('target_cost_center', 'source_contribution__cost_center',
                         'source_contribution__consumption_calc')
        for rule in rules:
            bills.extend(rule.build_bills(self, _active_rules=_active_rules))

        bills.sort(key=lambda bill: (bill.cost_center.text, bill.bill_date))
        return bills

    def calculate_bills_by_cost_center(self) -> AccountPeriodCalculation:
        """
        Berechnet alle Rechnungen dieser AccountPeriod, gruppiert nach CostCenter.

        Findet alle Bills, die zu dieser AccountPeriod gehören, gruppiert sie nach
        CostCenter und summiert die Beträge auf.

        Returns:
            AccountPeriodCalculation mit allen Details der Berechnung
        """
        # Alle Bills für diese AccountPeriod holen, inklusive dynamischer Rechnungen
        bills = self.get_all_bills()

        if not bills:
            return self.AccountPeriodCalculation(
                account_period=self,
                cost_center_summaries=[],
                grand_total=Decimal('0.00'),
                total_bill_count=0,
                cost_center_count=0
            )

        # Nach CostCenter gruppieren
        cost_center_groups = {}
        for bill in bills:
            cost_center = bill.cost_center
            if cost_center not in cost_center_groups:
                cost_center_groups[cost_center] = []
            cost_center_groups[cost_center].append(bill)

        # Zusammenfassungen erstellen
        cost_center_summaries = []
        grand_total = Decimal('0.00')
        total_bill_count = 0

        for cost_center, cost_center_bills in cost_center_groups.items():
            # Summe für dieses CostCenter berechnen
            total_amount = sum(bill.value for bill in cost_center_bills)
            bill_count = len(cost_center_bills)

            # Datumsbereich ermitteln
            bill_dates = [bill.bill_date for bill in cost_center_bills]
            date_range = {
                'earliest': min(bill_dates),
                'latest': max(bill_dates)
            }

            # CostCenterCalculation berechnen
            # Bei DIRECT werden die Bills übergeben, damit pro Bill der richtige Zeitraum verwendet wird
            cost_center_calculation = cost_center.calculate_total_consumption(
                start_date=self.start_date,
                end_date=self.end_date,
                bills=cost_center_bills
            )

            # Bei DIRECT: Prüfen ob mehrere Mieter/Leerstände vorhanden sind
            # Wenn ja, separate Summaries erstellen für jeden Mieter/Leerstand mit seinen Bills
            if (cost_center.distribution_type == 'DIRECT' and
                    len(cost_center_calculation.contribution_results) > 1):
                # Separate Summaries für jeden Mieter/Leerstand
                for contrib_result in cost_center_calculation.contribution_results:
                    # Bills für diesen Mieter/Leerstand
                    contrib_bills = contrib_result.assigned_bills or []
                    if not contrib_bills:
                        continue

                    contrib_total = sum(bill.value for bill in contrib_bills)
                    contrib_bill_count = len(contrib_bills)
                    contrib_bill_dates = [bill.bill_date for bill in contrib_bills]
                    contrib_date_range = {
                        'earliest': min(contrib_bill_dates),
                        'latest': max(contrib_bill_dates)
                    }

                    # Neue Calculation nur mit diesem einen Contribution Result (100%)
                    from .cost_center import CostCenter
                    single_contrib = contrib_result._replace(percentage=100.0)
                    single_calculation = CostCenter.CostCenterCalculation(
                        cost_center=cost_center,
                        calculation_period_start=contrib_result.period_start,
                        calculation_period_end=contrib_result.period_end,
                        contribution_results=[single_contrib],
                        total_consumption=Decimal('1'),
                        apartment_count=1,
                        total_consumption_unit="Anteil"
                    )

                    summary = self.CostCenterSummary(
                        cost_center=cost_center,
                        bills=contrib_bills,
                        total_amount=Decimal(str(contrib_total)),
                        bill_count=contrib_bill_count,
                        date_range=contrib_date_range,
                        cost_center_calculation=single_calculation
                    )

                    cost_center_summaries.append(summary)
                    grand_total += Decimal(str(contrib_total))
                    total_bill_count += contrib_bill_count
            else:
                # Standard: Eine Summary pro Kostenstelle
                summary = self.CostCenterSummary(
                    cost_center=cost_center,
                    bills=cost_center_bills,
                    total_amount=Decimal(str(total_amount)),
                    bill_count=bill_count,
                    date_range=date_range,
                    cost_center_calculation=cost_center_calculation
                )

                cost_center_summaries.append(summary)
                grand_total += Decimal(str(total_amount))
                total_bill_count += bill_count

        # Nach CostCenter-Text sortieren für konsistente Reihenfolge
        cost_center_summaries.sort(key=lambda x: x.cost_center.text)

        return self.AccountPeriodCalculation(
            account_period=self,
            cost_center_summaries=cost_center_summaries,
            grand_total=grand_total,
            total_bill_count=total_bill_count,
            cost_center_count=len(cost_center_summaries)
        )

    def get_cost_center_total(self, cost_center: 'CostCenter') -> Decimal:
        """
        Berechnet die Gesamtsumme aller Rechnungen für ein spezifisches CostCenter.

        Args:
            cost_center: Das CostCenter für das die Summe berechnet werden soll

        Returns:
            Gesamtsumme als Decimal
        """
        return sum((bill.value for bill in self.get_all_bills(cost_center=cost_center)), Decimal('0.00'))

    def get_bills_in_date_range(self, start_date: date = None, end_date: date = None):
        """
        Holt alle Bills dieser AccountPeriod in einem bestimmten Datumsbereich.

        Args:
            start_date: Startdatum (optional, default: self.start_date)
            end_date: Enddatum (optional, default: self.end_date)

        Returns:
            QuerySet von Bills
        """
        from .bill import Bill

        if start_date is None:
            start_date = self.start_date
        if end_date is None:
            end_date = self.end_date

        return Bill.objects.filter(
            account_period=self,
            bill_date__gte=start_date,
            bill_date__lte=end_date
        ).select_related('cost_center').order_by('bill_date')
