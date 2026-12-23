# ==============================================================================
# TEDARİKÇİ ARAÇLARI (supplier_tools.py)
# Amacı: Supplier Research Agent'ın belirli bir şirket (tenant_id) için
# tedarikçi tekliflerini çekmesi, MOQ/teslimat filtrelemesi ve puanlamasıdır.
# ==============================================================================

from langchain_core.tools import tool
from src.db.repository import ProcurementRepository


def create_supplier_tools(repo: ProcurementRepository, tenant_id: str) -> list:
    """Belirli bir şirket (tenant_id) için güvenli tedarikçi araştırma araçlarını üretir."""

    @tool
    def get_supplier_quotes_for_product(product_id: str) -> list[dict]:
        """Verilen ürün kodu için kayıtlı tüm tedarikçi fiyat tekliflerini getirir."""
        quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)
        return [q.model_dump() for q in quotes]

    @tool
    def filter_and_rank_quotes(
        product_id: str,
        required_quantity: int,
        max_lead_time_days: int = 14,
    ) -> list[dict]:
        """
        Tedarikçi tekliflerini minimum sipariş miktarı (MOQ) ve maksimum teslimat süresine
        göre filtreler; ardından fiyat, hız ve güvenilirlik puanına göre sıralar.
        """
        quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)

        # 1) Önce şartları karşılayan uygun teklifleri ayıkla
        eligible = [
            q
            for q in quotes
            if q.moq <= required_quantity and q.lead_time_days <= max_lead_time_days
        ]
        if not eligible:
            return []

        # 2) Şeffaf ve deterministik skorlama (0-100 arası):
        #    %50 fiyat avantajı + %30 güvenilirlik + %20 teslimat hızı
        min_price = min(q.unit_price for q in eligible)
        min_lead = min(q.lead_time_days for q in eligible)

        ranked: list[dict] = []
        for q in eligible:
            price_score = (min_price / q.unit_price) * 50.0
            reliability_part = (q.reliability_score / 5.0) * 30.0
            speed_score = (min_lead / q.lead_time_days) * 20.0
            total_score = round(price_score + reliability_part + speed_score, 2)

            ranked.append(
                {
                    **q.model_dump(),
                    "composite_score": total_score,
                }
            )

        # En yüksek puandan en düşüğe sırala
        ranked.sort(key=lambda item: item["composite_score"], reverse=True)
        return ranked

    return [get_supplier_quotes_for_product, filter_and_rank_quotes]
