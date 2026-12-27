# ==============================================================================
# LOJİSTİK VE SİPARİŞ ARAÇLARI (logistics_tools.py)
# Amacı: Yetkili onayı (Human-in-the-Loop) alındıktan sonra Logistics Agent'ın
# veritabanında resmi sipariş oluşturması ve durumunu takip etmesidir.
# ==============================================================================

from typing import Optional

from langchain_core.tools import tool
from src.db.repository import ProcurementRepository


def create_logistics_tools(repo: ProcurementRepository, tenant_id: str) -> list:
    """Belirli bir şirket (tenant_id) için güvenli sipariş ve lojistik araçlarını üretir."""

    @tool
    def create_purchase_order_tool(
        product_id: str,
        supplier_id: str,
        quantity: int,
        grand_total: float,
        lead_time_days: int,
        currency: str = "TRY",
        thread_id: Optional[str] = None,
        initiated_by_user_id: Optional[str] = None,
        approved_by_user_id: Optional[str] = None,
    ) -> dict:
        """Onaylanmış satın alma kararını resmi sipariş kaydına dönüştürür."""
        order = repo.create_purchase_order(
            tenant_id=tenant_id,
            product_id=product_id,
            supplier_id=supplier_id,
            quantity=quantity,
            grand_total=grand_total,
            currency=currency,
            lead_time_days=lead_time_days,
            thread_id=thread_id,
            initiated_by_user_id=initiated_by_user_id,
            approved_by_user_id=approved_by_user_id,
        )
        return order.model_dump()

    @tool
    def get_order_status_tool(order_id: str) -> dict:
        """Sipariş numarasına göre mevcut sipariş ve tahmini teslimat durumunu sorgular."""
        order = repo.get_purchase_order(tenant_id=tenant_id, order_id=order_id)
        if order is None:
            return {"found": False, "order_id": order_id, "error": "Sipariş bulunamadı."}
        return {"found": True, **order.model_dump()}

    return [create_purchase_order_tool, get_order_status_tool]
