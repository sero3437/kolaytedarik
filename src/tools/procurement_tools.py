# ==============================================================================
# SATIN ALMA HESAPLAMA ARAÇLARI (procurement_tools.py)
# Amacı: KURAL 1'i uygulamak — "Matematik ve bütçe kontrolü ASLA LLM'e bırakılmaz!"
# İndirim, KDV, ara toplam ve bütçe uygunluğu kuruşu kuruşuna Python'da hesaplanır.
# ==============================================================================

from langchain_core.tools import tool
from src.schemas.models import CostBreakdown


def create_procurement_tools() -> list:
    """Satın alma maliyet ve bütçe kontrol araçlarını oluşturup döndürür."""

    @tool
    def calculate_order_cost(
        unit_price: float,
        quantity: int,
        discount_rate: float = 0.0,
        tax_rate: float = 20.0,
        currency: str = "TRY",
    ) -> dict:
        """
        Birim fiyat, sipariş adedi, sözleşme indirim oranı (%) ve KDV oranına (%) göre
        kesin sipariş maliyet dökümünü (CostBreakdown) hesaplar.
        """
        if unit_price <= 0 or quantity <= 0:
            raise ValueError("Birim fiyat ve miktar 0'dan büyük olmalıdır.")
        if not (0.0 <= discount_rate <= 100.0):
            raise ValueError("İndirim oranı 0 ile 100 arasında olmalıdır.")
        if not (0.0 <= tax_rate <= 100.0):
            raise ValueError("KDV oranı 0 ile 100 arasında olmalıdır.")

        # Tüm para hesapları yuvarlama hatalarını önlemek için 2 ondalık basamağa sabitlenir.
        subtotal = round(unit_price * quantity, 2)
        discount_amount = round(subtotal * (discount_rate / 100.0), 2)
        net_total = round(subtotal - discount_amount, 2)
        tax_amount = round(net_total * (tax_rate / 100.0), 2)
        grand_total = round(net_total + tax_amount, 2)

        breakdown = CostBreakdown(
            unit_price=round(unit_price, 2),
            quantity=quantity,
            subtotal=subtotal,
            discount_rate=round(discount_rate, 2),
            discount_amount=discount_amount,
            net_total=net_total,
            tax_rate=round(tax_rate, 2),
            tax_amount=tax_amount,
            grand_total=grand_total,
            currency=currency,
        )
        return breakdown.model_dump()

    @tool
    def check_budget_compliance(grand_total: float, max_budget: float) -> dict:
        """Hesaplanan genel toplamın izin verilen maksimum bütçe sınırına uyup uymadığını denetler."""
        if max_budget <= 0:
            raise ValueError("Maksimum bütçe 0'dan büyük olmalıdır.")

        within_budget = grand_total <= max_budget
        difference = round(max_budget - grand_total, 2)

        return {
            "within_budget": within_budget,
            "grand_total": round(grand_total, 2),
            "max_budget": round(max_budget, 2),
            "remaining_budget": difference if within_budget else 0.0,
            "exceeded_by": abs(difference) if not within_budget else 0.0,
        }

    return [calculate_order_cost, check_budget_compliance]
