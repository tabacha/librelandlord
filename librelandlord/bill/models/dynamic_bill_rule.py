from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import List

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from .bill import Bill


def _format_number(value: Decimal) -> str:
    """Formatiert eine Zahl mit zwei Nachkommastellen und Dezimalkomma."""
    return f"{value:.2f}".replace('.', ',')


class DynamicBillRule(models.Model):
    """
    Berechnungsregel für dynamische Rechnungen.

    Übernimmt die Kosten eines Sonderpostens (CostCenterContribution ohne Wohnung) in eine
    andere Kostenstelle. Die Rechnung wird bei jeder Abrechnung neu berechnet und nie gespeichert.

    Beispiele:
    - Stromkosten / "Strom Heizung 5" → Heizkosten Haus 5
    - Heizkosten Haus 5 / "Warmwasser" → Erhitzung Warmwasser

    Die Regel greift in jedem Abrechnungszeitraum, in dem die Ziel-Kostenstelle mindestens eine
    echte Rechnung hat. Quelle sind die Zeiträume desselben Abrechnungsjahres, in denen die
    Quell-Kostenstelle echte Rechnungen hat.
    """
    text = models.CharField(max_length=60, verbose_name=_("Booking Text"))
    source_contribution = models.ForeignKey(
        'CostCenterContribution', on_delete=models.CASCADE,
        related_name='dynamic_bill_rules',
        limit_choices_to=Q(special_designation__gt='') & Q(cost_center__distribution_type='CONSUMPTION'),
        verbose_name="Quell-Position",
        help_text="Sonderposten ohne Wohnung, dessen Kostenanteil übernommen wird")
    target_cost_center = models.ForeignKey(
        'CostCenter', on_delete=models.CASCADE,
        related_name='dynamic_bill_rules',
        verbose_name="Ziel-Kostenstelle",
        help_text="Kostenstelle, auf die der Kostenanteil verteilt wird")
    first_billing_year = models.PositiveIntegerField(
        validators=[MinValueValidator(2000), MaxValueValidator(2100)],
        verbose_name="Ab Abrechnungsjahr",
        help_text="Frühere Jahre bleiben unverändert, z.B. weil dort manuelle Rechnungen existieren")
    last_billing_year = models.PositiveIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(2000), MaxValueValidator(2100)],
        verbose_name="Bis Abrechnungsjahr",
        help_text="Leer = unbegrenzt")
    show_in_tax_overview = models.BooleanField(
        default=True,
        verbose_name=_("Show in tax overview"),
        help_text=_("If checked, this bill will appear in the tax overview for the landlord."))

    class Meta:
        verbose_name = "Dynamische Rechnung (Regel)"
        verbose_name_plural = "Dynamische Rechnungen (Regeln)"
        ordering = ['target_cost_center__text', 'text']

    def __str__(self):
        return f"{self.text}: {self.source_contribution} → {self.target_cost_center}"

    def clean(self):
        if self.last_billing_year and self.first_billing_year and self.last_billing_year < self.first_billing_year:
            raise ValidationError({'last_billing_year': "Das letzte Jahr liegt vor dem ersten Jahr."})

        if not self.source_contribution_id or not self.target_cost_center_id:
            return
        source = self.source_contribution
        if (not source.special_designation or not source.consumption_calc_id
                or source.cost_center.distribution_type != 'CONSUMPTION'):
            raise ValidationError({
                'source_contribution': "Die Quell-Position muss ein Sonderposten mit Verbrauchsberechnung in einer "
                                       "verbrauchsbasierten Kostenstelle sein."})

        # Zirkelbezug: Führt ein Weg vom Ziel zurück zur Quelle?
        edges = list(DynamicBillRule.objects.exclude(pk=self.pk).values_list(
            'source_contribution__cost_center_id', 'target_cost_center_id'))
        pending, seen = [self.target_cost_center_id], set()
        while pending:
            current = pending.pop()
            if current == source.cost_center_id:
                raise ValidationError("Zirkelbezug: Die Quell-Kostenstelle hängt selbst von der Ziel-Kostenstelle ab.")
            if current not in seen:
                seen.add(current)
                pending.extend(target for origin, target in edges if origin == current)

    def _consumption(self, start_date: date, end_date: date) -> Decimal:
        """Verbrauch der Quell-Position, begrenzt auf die Gültigkeit der Verbrauchsberechnung."""
        calc = self.source_contribution.consumption_calc
        start = max(start_date, calc.start_date)
        end = min(end_date, calc.end_date) if calc.end_date else end_date
        if start >= end:
            return Decimal('0')
        return calc.calculate(start_date=start, end_date=end).final_result

    def build_bills(self, account_period, _active_rules=()) -> List[Bill]:
        """
        Berechnet die dynamischen Rechnungen dieser Regel für einen Ziel-Zeitraum.

        Betrag = Quellkosten / Gesamtverbrauch der Quelle * Verbrauch der Quell-Position.

        Liegt ein Quell-Zeitraum ganz im Ziel-Zeitraum, wird sein voller Anteil übernommen (eine
        Rechnung je Quell-Zeitraum). Andernfalls zählt der Verbrauch im Ziel-Zeitraum zum Preis des
        Quell-Zeitraums; dieser muss dann eindeutig sein.

        Returns:
            Nicht gespeicherte Bill-Objekte mit gesetztem dynamic_key

        Raises:
            ValueError: Wenn die Quelle fehlt, mehrdeutig ist oder nicht berechnet werden kann
        """
        from .account_period import AccountPeriod

        prefix = f"Dynamische Rechnung '{self.text}' für '{account_period}': "
        if self.pk in _active_rules:
            raise ValueError(prefix + "Zirkelbezug zwischen den Regeln")

        source_cost_center = self.source_contribution.cost_center
        source_periods = list(AccountPeriod.objects.filter(
            billing_year=account_period.billing_year, bill__cost_center=source_cost_center
        ).distinct().order_by('start_date'))
        if not source_periods:
            raise ValueError(
                prefix + f"Keine Rechnungen für die Quell-Kostenstelle '{source_cost_center}' "
                f"im Abrechnungsjahr {account_period.billing_year} gefunden")

        contained = [p for p in source_periods
                     if account_period.start_date <= p.start_date and p.end_date <= account_period.end_date]
        if len(contained) != len(source_periods) and len(source_periods) > 1:
            raise ValueError(
                prefix + "Mehrere Quell-Zeiträume, die nicht alle im Ziel-Zeitraum liegen: "
                + ", ".join(str(p) for p in source_periods))

        bills = []
        for source_period in source_periods:
            usage_period = source_period if contained else account_period
            try:
                source_bills = source_period.get_all_bills(
                    cost_center=source_cost_center, _active_rules=(*_active_rules, self.pk))
                source_total = sum((bill.value for bill in source_bills), Decimal('0'))
                total_consumption = source_cost_center.calculate_total_consumption(
                    start_date=source_period.start_date, end_date=source_period.end_date).total_consumption
                if not total_consumption:
                    raise ValueError(f"Gesamtverbrauch von '{source_cost_center}' ist 0")
                consumption = self._consumption(usage_period.start_date, usage_period.end_date)
            except ValueError as e:
                raise ValueError(prefix + str(e)) from e

            bill = Bill(
                text=self.text,
                bill_date=usage_period.end_date,
                bill_number="berechnet",
                value=(source_total * consumption / total_consumption).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP),
                from_date=usage_period.start_date,
                to_date=usage_period.end_date,
                cost_center=self.target_cost_center,
                account_period=account_period,
                show_in_tax_overview=self.show_in_tax_overview,
            )
            bill.dynamic_key = f"dynamic-{self.pk}-{account_period.pk}-{source_period.pk}"
            bill.dynamic_description = (
                f"{source_cost_center} ({source_period.start_date:%d.%m.%Y} - {source_period.end_date:%d.%m.%Y}): "
                f"{_format_number(source_total)} € / {_format_number(total_consumption)} "
                f"× {_format_number(consumption)}")
            bills.append(bill)
        return bills
